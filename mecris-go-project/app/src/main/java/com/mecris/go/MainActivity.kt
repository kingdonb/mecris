package com.mecris.go

import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.os.Build
import android.util.Log
import android.widget.Toast
import androidx.activity.ComponentActivity
import androidx.activity.compose.BackHandler
import androidx.activity.compose.setContent
import androidx.activity.result.ActivityResultLauncher
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.animation.animateColor
import androidx.compose.animation.core.*
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Info
import androidx.compose.material.icons.filled.Check
import androidx.compose.material.icons.filled.Person
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material.icons.filled.Settings
import androidx.compose.material.icons.filled.Star
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.foundation.text.KeyboardOptions
import com.mecris.go.profile.ProfilePreferencesManager
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.alpha
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Brush
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.activity.compose.rememberLauncherForActivityResult
import com.google.android.gms.location.LocationServices
import androidx.health.connect.client.HealthConnectClient
import androidx.health.connect.client.PermissionController
import androidx.health.connect.client.contracts.ExerciseRouteRequestContract
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.lifecycle.lifecycleScope
import androidx.work.Constraints
import androidx.work.NetworkType
import androidx.work.PeriodicWorkRequestBuilder
import androidx.work.WorkManager
import com.mecris.go.auth.AuthErrorReporter
import com.mecris.go.auth.AuthState
import com.mecris.go.auth.PocketIdAuthRepository
import net.openid.appauth.AuthState as AppAuthAuthState
import com.mecris.go.health.DataQualityReport
import com.mecris.go.health.HealthConnectManager
import com.mecris.go.health.TelemetryBanner
import com.mecris.go.health.WalkDataSummary
import com.mecris.go.health.WalkTransparency
import com.mecris.go.health.WalkHeuristicsWorker
import com.mecris.go.sync.SyncServiceApi
import com.mecris.go.sync.WalkDataSummaryDto
import com.mecris.go.sync.PersistenceManager
import com.mecris.go.sync.DashboardCache
import com.mecris.go.model.ClaudePlanState
import com.mecris.go.model.SystemPulse
import com.mecris.go.ui.ClaudePlanCard
import com.mecris.go.ui.SystemPulseCard
import kotlinx.coroutines.launch
import kotlinx.coroutines.withTimeoutOrNull
import kotlinx.coroutines.delay
import java.time.Instant
import retrofit2.HttpException
import com.google.gson.Gson
import com.mecris.go.sync.SyncResponse
import java.time.LocalDateTime
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import java.util.concurrent.TimeUnit
import kotlin.math.sin

class MainActivity : ComponentActivity() {

    private lateinit var pocketIdAuth: PocketIdAuthRepository
    private lateinit var healthConnectManager: HealthConnectManager
    private lateinit var persistenceManager: PersistenceManager

    private lateinit var syncApi: SyncServiceApi
    private val authResultLauncher = registerForActivityResult(ActivityResultContracts.StartActivityForResult()) { result ->
        Log.i("MainActivity", "authResultLauncher callback: resultCode=${result.resultCode}, data=${result.data}, extras=${result.data?.extras}")
        result.data?.let { pocketIdAuth.handleAuthorizationResponse(it) }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        Log.i("MainActivity", "onCreate called with intent=$intent, data=${intent?.data}")
        val errorReporter = AuthErrorReporter(this)
        pocketIdAuth = PocketIdAuthRepository.getInstance(
            context = this,
            errorReporter = errorReporter
        )
        intent?.let { pocketIdAuth.handleAuthorizationResponse(it) }
        // #363: a nag tap or START arrives here directly (no trampoline). Record it,
        // then show the dashboard as usual. Skipped on recreation (rotation).
        if (savedInstanceState == null) {
            com.mecris.go.sync.NagEventRecorder.handleActivityIntent(this, intent)
        }
        healthConnectManager = HealthConnectManager(this)
        persistenceManager = PersistenceManager(this)
        
        syncApi = SyncServiceApi.create(BackendManager.getBaseUrl(this))

        setupWorkManager()

        val requestPermissionActivityContract = PermissionController.createRequestPermissionResultContract()
        
        // Surgical refresh state
        var refreshTrigger by mutableIntStateOf(0)

        val requestForegroundPermissions = registerForActivityResult(requestPermissionActivityContract) { granted ->
            Log.d("MainActivity", "Foreground Permissions Result: $granted")
            refreshTrigger++
        }

        // Route permissions are high-sensitivity and require a per-session request
        val requestRoutePermission = registerForActivityResult(ExerciseRouteRequestContract()) { routeResult ->
            Log.d("MainActivity", "Route Permission Result: $routeResult")
            refreshTrigger++
        }

        val requestBackgroundPermission = registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
            Log.d("MainActivity", "Background Permission Result: $granted")
            refreshTrigger++
        }

        val requestNotificationPermission = registerForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
            Log.d("MainActivity", "Notification Permission Result: $granted")
            refreshTrigger++
        }

        setContent {
            MecrisTheme {
                MecrisDashboard(
                    auth = pocketIdAuth,
                    healthManager = healthConnectManager,
                    syncApi = syncApi,
                    persistenceManager = persistenceManager,
                    authResultLauncher = authResultLauncher,
                    refreshTrigger = refreshTrigger,
                    onRefreshRequested = { refreshTrigger++ },
                    onRequestForeground = { 
                        try {
                            Log.d("MainActivity", "Launching foreground request: ${healthConnectManager.foregroundPermissions}")
                            requestForegroundPermissions.launch(healthConnectManager.foregroundPermissions) 
                        } catch (e: Exception) {
                            Log.e("MainActivity", "Failed to launch foreground request: ${e.message}")
                            Toast.makeText(this@MainActivity, "Could not open permission dialog. Please check Health Connect settings.", Toast.LENGTH_LONG).show()
                        }
                    },
                    onRequestRoute = { sessionId ->
                        try {
                            Log.d("MainActivity", "Launching per-session route request for: $sessionId")
                            requestRoutePermission.launch(sessionId) 
                        } catch (e: Exception) {
                            Log.e("MainActivity", "Failed to launch route request: ${e.message}")
                            Toast.makeText(this@MainActivity, "Could not open permission dialog.", Toast.LENGTH_LONG).show()
                        }
                    },
                    onRequestBackground = { 
                        try {
                            Log.d("MainActivity", "Launching background request: ${healthConnectManager.backgroundPermission}")
                            requestBackgroundPermission.launch(healthConnectManager.backgroundPermission) 
                        } catch (e: Exception) {
                            Log.e("MainActivity", "Failed to launch background request: ${e.message}")
                            Toast.makeText(this@MainActivity, "Could not open permission dialog. Please check Health Connect settings.", Toast.LENGTH_LONG).show()
                        }
                    },
                    onGrantNotification = {
                        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                            requestNotificationPermission.launch(android.Manifest.permission.POST_NOTIFICATIONS)
                        }
                    },
                    onOpenSettings = {
                        val intent = Intent(HealthConnectClient.ACTION_HEALTH_CONNECT_SETTINGS)
                        try {
                            startActivity(intent)
                        } catch (e: Exception) {
                            Log.e("MainActivity", "Failed to open settings: ${e.message}")
                            Toast.makeText(this@MainActivity, "Could not open Health Connect settings", Toast.LENGTH_SHORT).show()
                        }
                    },
                    onOpenNotificationSettings = {
                        val intent = Intent().apply {
                            when {
                                Build.VERSION.SDK_INT >= Build.VERSION_CODES.O -> {
                                    action = android.provider.Settings.ACTION_APP_NOTIFICATION_SETTINGS
                                    putExtra(android.provider.Settings.EXTRA_APP_PACKAGE, packageName)
                                }
                                else -> {
                                    action = android.provider.Settings.ACTION_APPLICATION_DETAILS_SETTINGS
                                    data = Uri.fromParts("package", packageName, null)
                                }
                            }
                        }
                        try {
                            startActivity(intent)
                        } catch (e: Exception) {
                            Log.e("MainActivity", "Failed to open notification settings: ${e.message}")
                        }
                    }
                )
            }
        }
    }

    override fun onDestroy() {
        super.onDestroy()
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        Log.i("MainActivity", "onNewIntent called with intent=$intent, data=${intent.data}, extras=${intent.extras}")
        setIntent(intent)
        pocketIdAuth.handleAuthorizationResponse(intent)
        com.mecris.go.sync.NagEventRecorder.handleActivityIntent(this, intent)
    }

    private fun setupWorkManager() {
        val workManager = WorkManager.getInstance(this)
        // Battery diet (task 000622): hourly heartbeat instead of 15-min polling, only
        // with network available. UPDATE (not KEEP) so the new interval replaces the
        // already-enqueued 15-min schedule on app upgrade.
        val walkCheckRequest = PeriodicWorkRequestBuilder<WalkHeuristicsWorker>(
            60, TimeUnit.MINUTES
        ).setConstraints(
            Constraints.Builder()
                .setRequiredNetworkType(NetworkType.CONNECTED)
                .build()
        ).build()

        workManager.enqueueUniquePeriodicWork(
            "WalkHeuristicsSync",
            androidx.work.ExistingPeriodicWorkPolicy.UPDATE,
            walkCheckRequest
        )
    }
}

@Composable
fun MecrisTheme(content: @Composable () -> Unit) {
    MaterialTheme(
        colorScheme = darkColorScheme(
            primary = Color(0xFF00E5FF),
            secondary = Color(0xFF00C853),
            background = Color(0xFF121212),
            surface = Color(0xFF1E1E1E)
        ),
        content = content
    )
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun MecrisDashboard(
    auth: PocketIdAuthRepository,
    healthManager: HealthConnectManager,
    syncApi: SyncServiceApi,
    persistenceManager: PersistenceManager,
    authResultLauncher: ActivityResultLauncher<Intent>,
    refreshTrigger: Int,
    onRefreshRequested: () -> Unit,
    onRequestForeground: () -> Unit,
    onRequestRoute: (String) -> Unit,
    onRequestBackground: () -> Unit,
    onGrantNotification: () -> Unit,
    onOpenSettings: () -> Unit,
    onOpenNotificationSettings: () -> Unit
) {
    val snackbarHostState = remember { SnackbarHostState() }
    val authState by auth.authState.collectAsState()
    val scope = rememberCoroutineScope()
    val cache = remember { persistenceManager.loadDashboard() }
    val context = LocalContext.current
    val manager = remember { ProfilePreferencesManager(context) }
    
    var walkData by remember { mutableStateOf<WalkDataSummary?>(cache?.walkData) }
    var languageStats by remember { mutableStateOf<List<com.mecris.go.sync.LanguageStatDto>>(cache?.languageStats ?: emptyList()) }
    var aggregateStatus by remember { mutableStateOf<com.mecris.go.sync.AggregateStatusResponseDto?>(cache?.aggregateStatus) }
    var homeServerActive by remember { mutableStateOf<Boolean?>(cache?.homeServerActive) }
    var isLoading by remember { mutableStateOf(false) }
    var isFetching by remember { mutableStateOf(cache?.languageStats.isNullOrEmpty() && cache?.aggregateStatus == null) }
    var surgicalUpdateInProgress by remember { mutableStateOf(false) }

    var fetchError by remember { mutableStateOf<String?>(null) }
    var syncStatus by remember { mutableStateOf("Ready") }
    var lastSyncTime by remember { mutableStateOf(cache?.lastSyncTime ?: "") }

    LaunchedEffect(auth) {
        auth.errorEvents.collect { error ->
            if (error.isPermanent) {
                val message = "${error.errorCode}: ${error.message}"
                val result = snackbarHostState.showSnackbar(
                    message = message,
                    actionLabel = "OPEN AUTH",
                    duration = SnackbarDuration.Indefinite
                )
                if (result == SnackbarResult.ActionPerformed) {
                    auth.authenticateWithPasskey(authResultLauncher)
                }
            } else {
                if (auth.authState.value !is AuthState.Authenticated) {
                    Log.d("MainActivity", "Transient auth notice: ${error.errorCode} - ${error.message}")
                    syncStatus = "Offline (PocketID reconnecting)"
                }
            }
        }
    }

    LaunchedEffect(authState) {
        if (authState is AuthState.Authenticated) {
            snackbarHostState.currentSnackbarData?.dismiss()
            (context as? ComponentActivity)?.let { act ->
                act.intent?.removeExtra("trigger_auth")
                act.intent?.removeExtra("prefill_email")
            }
        } else if (authState is AuthState.Error && (authState as AuthState.Error).isPermanent) {
            val err = authState as AuthState.Error
            val result = snackbarHostState.showSnackbar(
                message = "${err.message}",
                actionLabel = "OPEN AUTH",
                duration = SnackbarDuration.Indefinite
            )
            if (result == SnackbarResult.ActionPerformed) {
                auth.authenticateWithPasskey(authResultLauncher)
            }
        }
    }

    val activity = context as? ComponentActivity
    LaunchedEffect(activity?.intent) {
        val intent = activity?.intent
        if (intent?.getBooleanExtra("trigger_auth", false) == true) {
            if (auth.authState.value !is AuthState.Authenticated) {
                val email = intent.getStringExtra("prefill_email")
                auth.authenticateWithPasskey(authResultLauncher, emailHint = email)
            }
            // Consume the intent so we don't trigger it again on config changes
            intent.removeExtra("trigger_auth")
            intent.removeExtra("prefill_email")
        }
    }

    // Proactive permission check for dashboard warning
    var hasForegroundPermission by remember { mutableStateOf(true) }
    val healthConnectAvailable by healthManager.isSupported.collectAsState()
    LaunchedEffect(refreshTrigger) {
        healthManager.refreshAvailability()
        hasForegroundPermission = healthManager.hasForegroundPermissions()
    }
    
    // UI State
    var showSystemHealth by remember { mutableStateOf(false) }
    var showProfileSettings by remember { mutableStateOf(false) }
    var showSovereignLab by remember { mutableStateOf(false) }

    // Keep screen awake while fetching so user sees Fetching→Success transition
    DisposableEffect(context, isFetching) {
        val window = (context as ComponentActivity).window
        window.setFlags(
            if (isFetching) android.view.WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON else 0,
            android.view.WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON
        )
        onDispose {
            window.clearFlags(android.view.WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        }
    }

    // Proactive profile fetch when authenticated AND trigger a full data refresh
    LaunchedEffect(authState) {
        if (authState is AuthState.Authenticated) {
            // Force a full data refresh when authentication state changes to Authenticated
            onRefreshRequested()
            scope.launch {
                try {
                    val token = auth.getAccessTokenSuspend()
                    if (token != null) {
                        val response = syncApi.getProfile("Bearer $token")
                        if (response.isSuccessful) {
                            val profile = response.body()
                            profile?.let {
                                // Sync local manager with DB data
                                it.phone_number?.let { p -> manager.setPhoneNumber(p) }
                                it.beeminder_user?.let { b -> manager.setBeeminderUser(b) }
                                it.latitude?.let { lat -> manager.setLatitude(lat.toString()) }
                                it.longitude?.let { lon -> manager.setLongitude(lon.toString()) }
                                it.vacation_mode_until?.let { v -> manager.setVacationModeUntil(v) }
                                manager.setAutonomousSyncEnabled(it.autonomous_sync_enabled)
                                Log.i("MecrisDashboard", "Profile synced from database.")
                            }
                        }
                    }
                } catch (e: kotlinx.coroutines.CancellationException) {
                    throw e
                } catch (e: Exception) {
                    Log.w("MecrisDashboard", "Failed to pre-fetch profile: ${e.message}")
                }
            }
        }
    }
    
    // Lifecycle listener to refresh on resume (with 30s debounce to prevent loops)
    val lifecycleOwner = androidx.lifecycle.compose.LocalLifecycleOwner.current
    var lastResumeRefresh by remember { mutableLongStateOf(0L) }
    
    DisposableEffect(lifecycleOwner) {
        val observer = LifecycleEventObserver { _, event ->
            if (event == Lifecycle.Event.ON_RESUME) {
                // Always read fresh local Health Connect data when the app comes to the foreground
                // (pure on-device read; does not trigger a cloud upload).
                scope.launch {
                    try {
                        walkData = healthManager.fetchRecentWalkData()
                    } catch (e: kotlinx.coroutines.CancellationException) {
                        throw e
                    } catch (e: Exception) {
                        Log.w("MecrisDashboard", "Resume Health Connect read failed: ${e.message}")
                    }
                }
                val now = System.currentTimeMillis()
                if (now - lastResumeRefresh > 30000L) { // 30 second debounce
                    Log.d("MecrisDashboard", "Activity resumed, triggering surgical refresh")
                    lastResumeRefresh = now
                    onRefreshRequested()
                } else {
                    Log.d("MecrisDashboard", "Activity resumed, skipping network refresh (debounced)")
                }
            }
        }
        lifecycleOwner.lifecycle.addObserver(observer)
        onDispose { lifecycleOwner.lifecycle.removeObserver(observer) }
    }

    // Opt-out preferences
    var collectDistance by remember { mutableStateOf(true) }
    var collectGpsRoutes by remember { mutableStateOf(true) }

    // Navigation: Handle system back press
    BackHandler(enabled = showProfileSettings) {
        showProfileSettings = false
    }
    BackHandler(enabled = showSystemHealth && !showProfileSettings) {
        showSystemHealth = false
    }
    BackHandler(enabled = showSovereignLab && !showProfileSettings && !showSystemHealth) {
        showSovereignLab = false
    }

    val forceSync = {
        scope.launch {
            isLoading = true
            syncStatus = "Syncing..."
            
            val currentWalk = healthManager.fetchRecentWalkData()
            walkData = currentWalk
            
            try {
                val token = auth.getAccessTokenSuspend()
                if (token != null) {
                    try {
                        val dto = WalkDataSummaryDto(
                            start_time = currentWalk.startTime.toString(),
                            end_time = Instant.now().toString(),
                            step_count = currentWalk.totalSteps.toInt(),
                            distance_meters = if (collectDistance) currentWalk.totalDistanceMeters else 0.0,
                            distance_source = if (collectDistance) currentWalk.distanceSource else "Opt-out",
                            confidence_score = 0.9,
                            gps_route_points = if (collectGpsRoutes) currentWalk.routePointCount else 0,
                            timezone = ZoneId.of("America/New_York").id
                        )
                        val walkResponse = syncApi.uploadWalk("Bearer $token", dto)
                        
                        if (walkResponse.isSuccessful) {
                            // Send heartbeat to register client presence in Neon
                            try {
                                val hbResponse = syncApi.sendHeartbeat(
                                    "Bearer $token",
                                    com.mecris.go.sync.HeartbeatRequestDto(
                                        role = "android_client",
                                        process_id = "com.mecris.go.ui",
                                        notifications_enabled = com.mecris.go.sync.NagNotificationManager.notificationsEnabled(context)
                                    )
                                )
                                if (!hbResponse.isSuccessful) {
                                    Log.w("MecrisDashboard", "Heartbeat failed: ${hbResponse.code()}")
                                }
                                // Task 588 Android hook: opening the dashboard also asks the
                                // backend for a Helix balance sync (leader charts helix-ml).
                                try {
                                    val hlx = syncApi.requestHelixBalanceSync("Bearer $token")
                                    if (hlx.isSuccessful) {
                                        Log.i("MecrisDashboard", "Helix balance sync requested; last known: ${hlx.body()?.last_balance ?: "none"} @ ${hlx.body()?.last_reading_ts ?: "n/a"}")
                                    } else {
                                        Log.w("MecrisDashboard", "Helix balance request code: ${hlx.code()}")
                                    }
                                } catch (e: Exception) {
                                    Log.w("MecrisDashboard", "Helix balance request exception (non-fatal): ${e.message}")
                                }
                            } catch (e: Exception) {
                                Log.w("MecrisDashboard", "Heartbeat exception (non-fatal): ${e.message}")
                            }

                            syncStatus = "Success"
                            lastSyncTime = LocalDateTime.now().format(DateTimeFormatter.ofPattern("HH:mm"))
                            // Refresh cloud aggregate status AFTER upload succeeds so the dashboard
                            // reflects the newly persisted walk instead of racing ahead of uploadWalk.
                            onRefreshRequested()
                        } else {
                            syncStatus = "Error: ${walkResponse.code()}"
                            Log.e("MecrisDashboard", "Sync failed with code: ${walkResponse.code()}")
                        }
                    } catch (e: Exception) {
                        syncStatus = "Error"
                        Log.e("MecrisDashboard", "Sync failed: ${e.message}")
                    } finally {
                        isLoading = false
                    }
                } else {
                    syncStatus = "Auth Required"
                    isLoading = false
                }
            } catch (e: Exception) {
                syncStatus = "Auth Error"
                isLoading = false
                Log.e("MecrisDashboard", "Auth failed during force sync: ${e.message}")
            }
        }
    }

    LaunchedEffect(refreshTrigger) {
        if (surgicalUpdateInProgress) {
            Log.d("MecrisDashboard", "Skipping full refresh: surgical update in progress")
            return@LaunchedEffect
        }

        // Always read fresh on-device Health Connect data on open, even when the remote
        // dashboard cache is still fresh (< 5m).
        try {
            walkData = healthManager.fetchRecentWalkData()
        } catch (e: kotlinx.coroutines.CancellationException) {
            throw e
        } catch (e: Exception) {
            Log.w("MecrisDashboard", "Local Health Connect read failed: ${e.message}")
        }

        val isStale = persistenceManager.isCacheStale()
        // Only skip remote fetch if this is the initial launch AND cache is fresh
        if (refreshTrigger == 0 && !isStale) {
            Log.d("MecrisDashboard", "Initial launch with fresh cache, skipping remote fetch.")
            isFetching = false
            return@LaunchedEffect
        }
        
        if (authState !is AuthState.Authenticated) {
            isFetching = false
            isLoading = false
            syncStatus = "Auth Required"
            return@LaunchedEffect
        }

        // Only show full-screen "FETCHING..." if we have no cached data at all
        isFetching = languageStats.isEmpty() && aggregateStatus == null
        isLoading = true
        syncStatus = "Fetching..."
        fetchError = null
        
        try {
            val token = auth.getAccessTokenSuspend()
            if (token != null) {
                try {
                    val healthResponse = syncApi.getHealth("Bearer $token")
                    if (healthResponse.isSuccessful) {
                        homeServerActive = healthResponse.body()?.home_server_active == true
                    }

                    // full=true: pulse modalities + claude_plan for the dashboard cards
                    val aggregateResponse = syncApi.getAggregateStatus("Bearer $token", full = true)
                    if (aggregateResponse.isSuccessful) {
                        aggregateStatus = aggregateResponse.body()
                    }
                    
                    val langResponse = syncApi.getLanguages("Bearer $token")
                    if (langResponse.isSuccessful && !surgicalUpdateInProgress) {
                        languageStats = langResponse.body()?.languages ?: emptyList()
                    }
                    
                    // We have DB data, so release the UI block immediately
                    isFetching = false

                    // #368: no cloud-sync trigger from the phone. The cloud cron
                    // (failover-sync) keeps language stats fresh; the web app keeps
                    // its own manual cloud-sync button.

                    // Save to cache
                    val now = LocalDateTime.now().format(DateTimeFormatter.ofPattern("HH:mm"))
                    lastSyncTime = now
                    persistenceManager.saveDashboard(DashboardCache(
                        walkData = walkData,
                        languageStats = languageStats,
                        aggregateStatus = aggregateStatus,
                        homeServerActive = homeServerActive,
                        lastSyncTime = now
                    ))
                    if (syncStatus == "Fetching...") syncStatus = "Success"
                } catch (e: HttpException) {
                    val errorBody = e.response()?.errorBody()?.string()
                    val detail = try {
                        Gson().fromJson(errorBody, SyncResponse::class.java).message
                    } catch (ex: Exception) {
                        errorBody ?: e.message()
                    }
                    Log.e("MecrisDashboard", "Failed to fetch remote data: $detail")
                    fetchError = detail
                    syncStatus = "Error"
                } catch (e: kotlinx.coroutines.CancellationException) {
                    throw e
                } catch (e: Exception) {
                    Log.e("MecrisDashboard", "Failed to fetch remote data: ${e.message}")
                    fetchError = e.message ?: "Unknown error"
                    syncStatus = "Error"
                } finally {
                    isFetching = false
                    isLoading = false
                }
            } else {
                isFetching = false
                isLoading = false
                syncStatus = if (authState is AuthState.Authenticated) "Network Error" else "Auth Required"
            }
        } catch (e: kotlinx.coroutines.CancellationException) {
            throw e
        } catch (e: Exception) {
            Log.e("MecrisDashboard", "Auth refresh failed: ${e.message}")
            isFetching = false
            isLoading = false
            syncStatus = "Auth Error"
        }
    }

    Scaffold(
        snackbarHost = { SnackbarHost(snackbarHostState) },
        topBar = {
            TopAppBar(
                title = { 
                    Text(
                        "MECRIS NEURAL LINK", 
                        letterSpacing = 1.sp, 
                        fontWeight = FontWeight.Black,
                        maxLines = 1,
                        overflow = androidx.compose.ui.text.style.TextOverflow.Ellipsis,
                        style = MaterialTheme.typography.titleMedium
                    ) 
                },
                actions = {
                    IconButton(onClick = {
                        showSovereignLab = !showSovereignLab
                        if (showSovereignLab) {
                            showProfileSettings = false
                            showSystemHealth = false
                        }
                    }) {
                        Icon(
                            imageVector = Icons.Default.Star, 
                            contentDescription = "Sovereign Lab",
                            tint = if (showSovereignLab) Color(0xFF00E5FF) else Color.White
                        )
                    }
                    IconButton(onClick = {
                        showProfileSettings = !showProfileSettings
                        if (showProfileSettings) {
                            showSystemHealth = false
                            showSovereignLab = false
                        }
                    }) {
                        Icon(Icons.Default.Person, contentDescription = "Profile Settings")
                    }
                    IconButton(onClick = {
                        showSystemHealth = !showSystemHealth
                        if (showSystemHealth) {
                            showProfileSettings = false
                            showSovereignLab = false
                        }
                    }) {
                        Icon(if (showSystemHealth) Icons.Default.Info else Icons.Default.Settings, contentDescription = "System Health")
                    }
                    IconButton(onClick = { forceSync() }, enabled = !isLoading) {
                        Icon(Icons.Default.Refresh, contentDescription = "Force Sync")
                    }
                },
                colors = TopAppBarDefaults.topAppBarColors(
                    containerColor = Color.Black,
                    titleContentColor = Color(0xFF00E5FF)
                )
            )
        }
    ) { padding ->
        Column(
            modifier = Modifier
                .padding(padding)
                .fillMaxSize()
                .verticalScroll(rememberScrollState())
                .padding(16.dp)
        ) {
            if (showProfileSettings) {
                ProfileSettingsScreen(
                    context = context,
                    manager = manager,
                    auth = auth,
                    syncApi = syncApi,
                    aggregateStatus = aggregateStatus,
                    onLogOut = {
                        auth.signOut()
                        showProfileSettings = false
                    }
                )
            } else if (showSovereignLab) {
                SovereignLabScreen(
                    context = context,
                    manager = manager,
                    syncApi = syncApi,
                    walkData = walkData,
                    aggregateStatus = aggregateStatus,
                    auth = auth
                )
            } else if (showSystemHealth) {
                SystemHealthScreen(
                    auth = auth,
                    authState = authState,
                    authResultLauncher = authResultLauncher,
                    healthManager = healthManager,
                    walkData = walkData,
                    collectDistance = collectDistance,
                    onCollectDistanceChange = { collectDistance = it },
                    collectGpsRoutes = collectGpsRoutes,
                    onCollectGpsRoutesChange = { collectGpsRoutes = it },
                    onRequestForeground = { 
                        Log.d("MainActivity", "Launching foreground request: ${healthManager.foregroundPermissions}")
                        onRequestForeground() 
                    },
                    onRequestRoute = onRequestRoute,
                    onRequestBackground = onRequestBackground,
                    onGrantNotification = onGrantNotification,
                    onOpenSettings = onOpenSettings,
                    onOpenNotificationSettings = onOpenNotificationSettings
                )
            } else {
                MainNeuralDashboard(
                    walkData = walkData,
                    languageStats = languageStats,
                    aggregateStatus = aggregateStatus,
                    homeServerActive = homeServerActive,
                    syncStatus = syncStatus,
                    lastSyncTime = lastSyncTime,
                    isLoading = isLoading,
                    isFetching = isFetching,
                    fetchError = fetchError,
                    collectDistance = collectDistance,
                    collectGpsRoutes = collectGpsRoutes,
                    hasForegroundPermission = hasForegroundPermission,
                    healthConnectAvailable = healthConnectAvailable,
                    onForceSync = { forceSync() },
                    onOpenSystemHealth = { showSystemHealth = true },
                    onRequestRoute = onRequestRoute,
                    surgicalUpdateInProgress = surgicalUpdateInProgress,
                    onSignIn = { auth.authenticateWithPasskey(authResultLauncher) },
                    isAuthenticated = authState is AuthState.Authenticated,
                    onMultiplierChange = { name, multiplier ->
                        val oldStats = languageStats
                        // 1. Optimistic UI update
                        languageStats = languageStats.map {
                            if (it.name.equals(name, ignoreCase = true)) {
                                it.copy(pump_multiplier = multiplier)
                            } else it
                        }
                        
                        scope.launch {
                            surgicalUpdateInProgress = true
                            try {
                                val token = auth.getAccessTokenSuspend()
                                if (token != null) {
                                    val response = syncApi.updateMultiplier(
                                        "Bearer $token",
                                        com.mecris.go.sync.MultiplierRequestDto(name, multiplier)
                                    )
                                    if (!response.isSuccessful) {
                                        val errorBody = response.errorBody()?.string()
                                        val detail = try {
                                            Gson().fromJson(errorBody, SyncResponse::class.java).message
                                        } catch (e: Exception) {
                                            errorBody ?: "Code ${response.code()}"
                                        }
                                        throw Exception(detail)
                                    }
                                    
                                    // Save the optimistic state to cache on success
                                    persistenceManager.saveDashboard(DashboardCache(
                                        walkData = walkData,
                                        languageStats = languageStats,
                                        aggregateStatus = aggregateStatus,
                                        homeServerActive = homeServerActive,
                                        lastSyncTime = lastSyncTime
                                    ))
                                    
                                    // Give the backend a moment to settle
                                    kotlinx.coroutines.delay(2000)
                                    // Trigger refresh
                                    onRefreshRequested()
                                } else {
                                    Toast.makeText(context, "Authentication required", Toast.LENGTH_SHORT).show()
                                    languageStats = oldStats
                                }
                            } catch (e: Exception) {
                                Log.e("MecrisApp", "Failed to update multiplier: ${e.message}")
                                Toast.makeText(context, "Link failure: ${e.message}", Toast.LENGTH_SHORT).show()
                                // 2. Revert on failure
                                languageStats = oldStats
                            } finally {
                                surgicalUpdateInProgress = false
                            }
                        }
                    }
                )
            }
        }
    }
}

@Composable
fun MainNeuralDashboard(
    walkData: WalkDataSummary?,
    languageStats: List<com.mecris.go.sync.LanguageStatDto>,
    aggregateStatus: com.mecris.go.sync.AggregateStatusResponseDto?,
    homeServerActive: Boolean?,
    syncStatus: String,
    lastSyncTime: String,
    isLoading: Boolean,
    isFetching: Boolean,
    fetchError: String?,
    collectDistance: Boolean,
    collectGpsRoutes: Boolean,
    hasForegroundPermission: Boolean,
    healthConnectAvailable: Boolean,
    onForceSync: () -> Unit,
    onOpenSystemHealth: () -> Unit,
    onRequestRoute: (String) -> Unit,
    surgicalUpdateInProgress: Boolean,
    onMultiplierChange: (String, Double) -> Unit,
    onSignIn: () -> Unit,
    isAuthenticated: Boolean
) {
    if (!isAuthenticated) {
        Surface(
            onClick = onSignIn,
            color = Color(0xFF001219), // Deep space blue
            shape = RoundedCornerShape(12.dp),
            modifier = Modifier.fillMaxWidth().padding(bottom = 24.dp),
            border = androidx.compose.foundation.BorderStroke(1.dp, Color(0xFF00E5FF).copy(alpha = 0.5f))
        ) {
            Column(
                modifier = Modifier.padding(24.dp),
                horizontalAlignment = Alignment.CenterHorizontally
            ) {
                Text("📡", fontSize = 32.sp)
                Spacer(modifier = Modifier.height(16.dp))
                Text(
                    "NEURAL LINK DISCONNECTED", 
                    style = MaterialTheme.typography.titleMedium, 
                    color = Color(0xFF00E5FF), 
                    fontWeight = FontWeight.Black,
                    letterSpacing = 1.sp
                )
                Text(
                    "Establish OIDC identity to synchronize cloud goals and Claude plan status.", 
                    style = MaterialTheme.typography.bodySmall, 
                    color = Color.LightGray,
                    modifier = Modifier.padding(top = 8.dp),
                    textAlign = androidx.compose.ui.text.style.TextAlign.Center
                )
                Spacer(modifier = Modifier.height(24.dp))
                Button(
                    onClick = onSignIn,
                    colors = ButtonDefaults.buttonColors(containerColor = Color(0xFF00E5FF), contentColor = Color.Black)
                ) {
                    Text("AUTHORIZE WITH PASSKEY", fontWeight = FontWeight.Bold)
                }
            }
        }
    }

    val telemetryBanner = TelemetryBanner.of(healthConnectAvailable, hasForegroundPermission)
    if (telemetryBanner != TelemetryBanner.NONE) {
        Surface(
            onClick = onOpenSystemHealth,
            color = Color(0xFF330000), // Deep red
            shape = RoundedCornerShape(8.dp),
            modifier = Modifier.fillMaxWidth().padding(bottom = 16.dp)
        ) {
            Row(
                modifier = Modifier.padding(16.dp),
                verticalAlignment = Alignment.CenterVertically
            ) {
                Text("🚫", fontSize = 24.sp)
                Spacer(modifier = Modifier.width(16.dp))
                Column {
                    Text(
                        if (telemetryBanner == TelemetryBanner.HEALTH_CONNECT_UNAVAILABLE) "HEALTH CONNECT UNAVAILABLE" else "HEALTH TELEMETRY OFFLINE",
                        style = MaterialTheme.typography.labelMedium, 
                        color = Color(0xFFFF1744), 
                        fontWeight = FontWeight.Bold
                    )
                    Text(
                        telemetryBanner.message,
                        style = MaterialTheme.typography.bodySmall, 
                        color = Color.White
                    )
                }
            }
        }
    }

    val effectiveAggregateStatus = reconcileLocalWalkStatus(aggregateStatus, walkData)

    MajestyCakeWidget(status = effectiveAggregateStatus)

    Text(
        text = "SYSTEM MOMENTUM",
        style = MaterialTheme.typography.labelSmall,
        color = Color.Gray
    )
    Box(
        modifier = Modifier
            .fillMaxWidth()
            .height(200.dp)
    ) {
        val momentumValue = calculateMomentum(isFetching, effectiveAggregateStatus, walkData)
        val orbState = momentumOrbState(momentumValue, isAllClear = effectiveAggregateStatus?.all_clear == true)
        val isStable = orbState == MomentumOrbState.STABLE || orbState == MomentumOrbState.ALL_CLEAR

        MomentumVisualizer(momentum = momentumValue, isAllClear = effectiveAggregateStatus?.all_clear == true, overrideColor = if (isFetching) Color.White else null)

        Column(modifier = Modifier.align(Alignment.BottomCenter).padding(bottom = 8.dp),
               horizontalAlignment = Alignment.CenterHorizontally) {
            Text(
                text = if (isFetching) "FETCHING..." else if (orbState == MomentumOrbState.ALL_CLEAR) "ALL CLEAR" else if (isStable) "STABLE" else "CRITICAL",
                style = MaterialTheme.typography.labelLarge,
                color = if (isFetching) Color.White else if (isStable) Color(0xFF00C853) else Color(0xFFFF1744),
                fontWeight = FontWeight.ExtraBold,
                letterSpacing = 2.sp
            )
            // #62: where today's numbers came from.
            walkData?.let { WalkTransparency.of(it) }?.let { t ->
                Text(
                    text = "${t.sessionsLabel} · ${t.routeLabel}",
                    style = MaterialTheme.typography.labelSmall,
                    color = Color(0xFF00E5FF),
                    fontWeight = FontWeight.Bold
                )
                Text(
                    text = if (collectDistance) t.distanceLabel else "DISTANCE: OPTED OUT",
                    style = MaterialTheme.typography.labelSmall,
                    color = if (t.isEstimated && collectDistance) Color(0xFFFFD600) else Color.LightGray,
                    fontWeight = FontWeight.Bold
                )
            }
        }
    }

    // Sync Status Row
    Row(
        modifier = Modifier.fillMaxWidth().padding(vertical = 4.dp),
        horizontalArrangement = Arrangement.Center,
        verticalAlignment = Alignment.CenterVertically
    ) {
        // System Health Indicator
        homeServerActive?.let { active ->
            val statusColor = if (active) Color(0xFF00C853) else Color(0xFFFFD600)
            val statusLabel = if (active) "HOME: ONLINE" else "CLOUD: AUTONOMOUS"
            Surface(
                color = statusColor.copy(alpha = 0.2f),
                shape = RoundedCornerShape(4.dp),
                modifier = Modifier.padding(end = 8.dp)
            ) {
                Text(
                    text = statusLabel,
                    modifier = Modifier.padding(horizontal = 6.dp, vertical = 2.dp),
                    style = MaterialTheme.typography.labelSmall,
                    color = statusColor,
                    fontWeight = FontWeight.ExtraBold
                )
            }
        }

        Text(
            text = "CLOUD SYNC: ",
            style = MaterialTheme.typography.labelSmall,
            color = Color.Gray
        )
        Text(
            text = if (lastSyncTime.isEmpty()) "READY" else "$syncStatus ($lastSyncTime)",
            style = MaterialTheme.typography.labelSmall,
            color = if (syncStatus == "Success") Color(0xFF00C853) else if (syncStatus == "Error") Color.Red else Color.LightGray,
            fontWeight = FontWeight.Bold
        )

        Spacer(modifier = Modifier.width(16.dp))

        TextButton(
            onClick = onForceSync,
            modifier = Modifier.height(32.dp),
            enabled = !isLoading
        ) {
            Text(if (isLoading) "SYNCING..." else "FORCE SYNC", 
                 style = MaterialTheme.typography.labelSmall, 
                 color = Color(0xFF00E5FF))
        }
    }

    Spacer(modifier = Modifier.height(16.dp))

    // GPS Route Opportunity! (The Christmas Tree)
    val sessionId = walkData?.consentableSessionId
    if (sessionId != null) {
        val infiniteTransition = rememberInfiniteTransition(label = "christmas_tree")
        val glowColor by infiniteTransition.animateColor(
            initialValue = Color(0xFF00C853), // Green
            targetValue = Color(0xFF00E5FF),  // Cyan
            animationSpec = infiniteRepeatable(
                animation = tween(1000, easing = LinearEasing),
                repeatMode = RepeatMode.Reverse
            ),
            label = "glow"
        )

        Button(
            onClick = { onRequestRoute(sessionId) },
            modifier = Modifier
                .fillMaxWidth()
                .padding(vertical = 8.dp)
                .background(Brush.horizontalGradient(listOf(Color(0xFF004D40), Color(0xFF006064))), shape = RoundedCornerShape(8.dp)),
            colors = ButtonDefaults.buttonColors(containerColor = Color.Transparent),
            elevation = ButtonDefaults.buttonElevation(defaultElevation = 8.dp)
        ) {
            Text(
                "🌟 UNLOCK GPS ROUTE 🌟",
                style = MaterialTheme.typography.labelLarge,
                color = glowColor,
                fontWeight = FontWeight.Black,
                letterSpacing = 1.sp
            )
        }
        Spacer(modifier = Modifier.height(16.dp))
    }

    // Data Quality Alert (Compact link to settings)
    walkData?.let { data ->
        val hasDistanceIssue = data.qualityReport.issues.any { it.contains("distance", ignoreCase = true) } && collectDistance
        val hasGpsIssue = data.qualityReport.issues.any { it.contains("GPS", ignoreCase = true) } && collectGpsRoutes

        if (hasDistanceIssue || hasGpsIssue) {
            Surface(
                onClick = onOpenSystemHealth,
                color = Color(0xFF332B00), // Dark yellow
                shape = RoundedCornerShape(8.dp),
                modifier = Modifier.fillMaxWidth()
            ) {
                Row(
                    modifier = Modifier.padding(12.dp),
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Text("⚠️", fontSize = 20.sp)
                    Spacer(modifier = Modifier.width(12.dp))
                    Column(modifier = Modifier.weight(1f)) {
                        Text("DATA QUALITY ALERT", style = MaterialTheme.typography.labelSmall, color = Color(0xFFFFD600), fontWeight = FontWeight.Bold)
                        Text("System is reporting degraded telemetry. Click to resolve.", style = MaterialTheme.typography.bodySmall, color = Color.White)
                    }
                }
            }
            Spacer(modifier = Modifier.height(16.dp))
        }
    }

    // #344: the Claude plan card replaces the API-era VIRTUAL BUDGET odometer.
    // Re-derived against the clock on every composition, so cached data ages honestly.
    ClaudePlanCard(view = ClaudePlanState.derive(aggregateStatus?.claude_plan, Instant.now()))
    SystemPulseCard(rows = SystemPulse.rows(aggregateStatus))

    Spacer(modifier = Modifier.height(8.dp))
    val todaySteps = walkData?.totalSteps ?: 0L
    OdometerView(
        value = todaySteps.toDouble(),
        label = "TODAY'S STEPS (GOAL: 2,000)",
        symbol = "",
        suffix = "STEPS",
        digitColor = if (todaySteps >= 2000L) Color(0xFF00C853) else Color(0xFF00E5FF),
        digits = 5,
        decimalPlaces = 0
    )

    val miles = (walkData?.totalDistanceMeters ?: 0.0) / 1609.34
    OdometerView(
        value = miles,
        label = "TODAY'S DISTANCE",
        symbol = "",
        suffix = "MI",
        digitColor = Color(0xFF00E5FF),
        digits = 4,
        decimalPlaces = 2
    )

    if ((walkData?.routePointCount ?: 0) > 0) {
        Spacer(modifier = Modifier.height(16.dp))
        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.Center,
            verticalAlignment = Alignment.CenterVertically
        ) {
            Text("📍", fontSize = 16.sp)
            Spacer(modifier = Modifier.width(8.dp))
            Text(
                text = "${walkData?.routePointCount} GPS POINTS CAPTURED",
                style = MaterialTheme.typography.labelSmall,
                color = Color(0xFF00C853),
                fontWeight = FontWeight.Bold,
                letterSpacing = 1.sp
            )
        }
    }
    
    Spacer(modifier = Modifier.height(24.dp))
    
    Text(
        text = "LANGUAGE LIABILITIES (THE REVIEW PUMP)",
        style = MaterialTheme.typography.labelSmall,
        color = Color.Gray
    )
    
    Spacer(modifier = Modifier.height(12.dp))
    
    if (languageStats.isEmpty()) {
        Text(
            text = if (isFetching) "FETCHING..." else if (fetchError != null) "SYNC ERROR" else "NO REVIEWS",
            style = MaterialTheme.typography.bodySmall,
            color = if (fetchError != null) Color(0xFFFF1744) else Color.DarkGray
        )
    } else {
        languageStats.sortedBy { if (it.has_goal) it.safebuf else 999 }.forEach { stat ->
            ReviewPumpWidget(
                stat = stat,
                surgicalUpdateInProgress = surgicalUpdateInProgress,
                onMultiplierChange = onMultiplierChange
            )
            Spacer(modifier = Modifier.height(16.dp))
        }
    }
}

@Composable
fun ReviewPumpWidget(
    stat: com.mecris.go.sync.LanguageStatDto,
    surgicalUpdateInProgress: Boolean,
    onMultiplierChange: (String, Double) -> Unit
) {
    // 1. OPTIMISTIC STATE: We keep a local copy of the multiplier so the UI reacts instantly
    var localMultiplier by remember(stat.name, stat.pump_multiplier) { 
        mutableStateOf(stat.pump_multiplier ?: 1.0) 
    }
    
    val currentDisplayMultiplier = if (surgicalUpdateInProgress) localMultiplier else (stat.pump_multiplier ?: 1.0)
    val leverName = com.mecris.go.sync.ReviewPumpCalculator.getLeverName(currentDisplayMultiplier)
    val absoluteTarget = stat.absolute_target ?: (stat.daily_completions + (stat.target_flow_rate ?: 0.0).toInt())
    val remainingToday = stat.target_flow_rate
        ?: com.mecris.go.sync.ReviewPumpCalculator.calculateTargetFlowRate(currentDisplayMultiplier, stat.current, stat.tomorrow)
    val goalMet = com.mecris.go.sync.ReviewPumpCalculator.calculateGoalMet(stat.goal_met, stat.target_flow_rate)
    val outstandingDebt = stat.outstanding_debt ?: stat.current
    val debtCoverageRatio = com.mecris.go.sync.ReviewPumpCalculator.calculateDebtCoverageRatio(stat.daily_completions, outstandingDebt)

    // NEW LOGIC: Progress is relative to the absolute target (the white line)
    // If absoluteTarget is 0, we are at 100% if goalMet
    val flowFillRatio = if (absoluteTarget > 0) {
        (stat.daily_completions.toFloat() / absoluteTarget.toFloat()).coerceIn(0.0f, 1.0f)
    } else if (goalMet) 1.0f else 0.0f
    
    val isPlayMode = com.mecris.go.sync.ReviewPumpCalculator.calculateIsPlayMode(outstandingDebt, remainingToday.toInt())
    val beckonSignal = com.mecris.go.sync.ReviewPumpCalculator.calculateBeckonSignal(outstandingDebt)

    val accentColor = if (stat.name.equals("ARABIC", ignoreCase = true)) Color(0xFFFFD600) 
                      else if (stat.name.equals("GREEK", ignoreCase = true)) Color(0xFF00E5FF) 
                      else Color.White

    Surface(
        modifier = Modifier
            .fillMaxWidth()
            .then(if (!stat.has_goal) Modifier.alpha(0.6f) else Modifier),
        color = Color(0xFF1E1E1E),
        shape = RoundedCornerShape(12.dp),
        border = androidx.compose.foundation.BorderStroke(1.dp, accentColor.copy(alpha = 0.3f))
    ) {
        Column(modifier = Modifier.padding(16.dp)) {
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically
            ) {
                Column {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Text(
                            text = stat.name.uppercase(),
                            style = MaterialTheme.typography.titleMedium,
                            color = accentColor,
                            fontWeight = FontWeight.Black,
                            letterSpacing = 1.sp
                        )
                        if (!stat.has_goal) {
                            Spacer(modifier = Modifier.width(8.dp))
                            Surface(
                                color = Color.DarkGray,
                                shape = RoundedCornerShape(4.dp)
                            ) {
                                Text(
                                    text = "NO GOAL",
                                    modifier = Modifier.padding(horizontal = 4.dp, vertical = 2.dp),
                                    style = MaterialTheme.typography.labelSmall,
                                    color = Color.LightGray,
                                    fontSize = 8.sp
                                )
                            }
                        }
                        if (isPlayMode) {
                            Spacer(modifier = Modifier.width(8.dp))
                            Surface(
                                color = Color(0xFFFFB300).copy(alpha = 0.15f),
                                shape = RoundedCornerShape(4.dp)
                            ) {
                                Text(
                                    text = "PLAY MODE",
                                    modifier = Modifier.padding(horizontal = 4.dp, vertical = 2.dp),
                                    style = MaterialTheme.typography.labelSmall,
                                    color = Color(0xFFFFB300),
                                    fontWeight = FontWeight.Bold,
                                    fontSize = 8.sp
                                )
                            }
                        }
                    }
                    Text(
                        text = "DEBT: ${stat.current} CARDS",
                        style = MaterialTheme.typography.labelSmall,
                        color = Color.Gray
                    )
                }
                
                Column(horizontalAlignment = Alignment.End) {
                    if (beckonSignal) {
                        Surface(
                            color = Color(0xFFE040FB).copy(alpha = 0.15f),
                            shape = RoundedCornerShape(4.dp)
                        ) {
                            Text(
                                text = "BECKON ✦",
                                modifier = Modifier.padding(horizontal = 6.dp, vertical = 2.dp),
                                style = MaterialTheme.typography.labelSmall,
                                color = Color(0xFFE040FB),
                                fontWeight = FontWeight.Bold,
                                fontSize = 8.sp
                            )
                        }
                        Spacer(modifier = Modifier.height(4.dp))
                    }
                    Surface(
                        color = accentColor.copy(alpha = 0.1f),
                        shape = RoundedCornerShape(4.dp)
                    ) {
                        Text(
                            text = leverName.uppercase(),
                            modifier = Modifier.padding(horizontal = 8.dp, vertical = 4.dp),
                            style = MaterialTheme.typography.labelSmall,
                            color = accentColor,
                            fontWeight = FontWeight.Bold
                        )
                    }
                }
            }

            Spacer(modifier = Modifier.height(12.dp))

            // Liability Numbers
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween
            ) {
                Column {
                    Text("TOMORROW", style = MaterialTheme.typography.labelSmall, color = Color.Gray)
                    Text("+${stat.tomorrow}", style = MaterialTheme.typography.titleSmall, color = Color.White, fontWeight = FontWeight.Bold)
                }
                Column(horizontalAlignment = Alignment.End) {
                    Text("7 DAY", style = MaterialTheme.typography.labelSmall, color = Color.Gray)
                    Text("+${stat.next_7_days}", style = MaterialTheme.typography.titleSmall, color = Color.White, fontWeight = FontWeight.Bold)
                }
            }

            Spacer(modifier = Modifier.height(16.dp))

            // The Pressure Gauge
            Box(
                modifier = Modifier
                    .fillMaxWidth()
                    .height(80.dp) // Taller for more impact
                    .background(Color.Black, RoundedCornerShape(8.dp))
                    .padding(8.dp),
                contentAlignment = Alignment.CenterStart
            ) {
                // Background Track
                Box(
                    modifier = Modifier
                        .fillMaxWidth()
                        .height(8.dp)
                        .background(Color(0xFF333333), RoundedCornerShape(4.dp))
                )

                // Flow Fill Bar — daily_completions progress toward target_flow_rate
                if (flowFillRatio > 0f) {
                    Box(
                        modifier = Modifier
                            .fillMaxWidth(fraction = flowFillRatio)
                            .height(8.dp)
                            .background(
                                if (goalMet) Color(0xFF00C853) else Color(0xFFFFB300),
                                RoundedCornerShape(4.dp)
                            )
                    )
                }

                // The Target Marker (The Finish Line)
                // Since flowFillRatio is relative to absoluteTarget, the target is always at 100%
                val targetPos = 1.0f

                Canvas(modifier = Modifier.fillMaxSize()) {
                    val x = size.width * targetPos
                    drawLine(
                        color = Color.White.copy(alpha = 0.8f),
                        start = Offset(x, 0f),
                        end = Offset(x, size.height),
                        strokeWidth = 6f
                    )
                    
                    // Add a subtle benchmark marker at 1000 cards if the target is significantly different
                    if (absoluteTarget > 0 && absoluteTarget < 800) {
                        val benchmarkPos = (1000f / absoluteTarget.toFloat()).coerceIn(0f, 2f) 
                        if (benchmarkPos <= 1.0f) {
                            // This would mean 1000 is inside the bar, but absoluteTarget is the goal.
                            // Actually, let's keep it simple: White line = The Goal.
                        }
                    }

                    // Secondary Debt Coverage Indicator — thin line on bottom edge
                    // Amber = debt not cleared; Green = debt fully cleared today
                    val debtLineEnd = size.width * debtCoverageRatio.coerceAtMost(1.0f)
                    val debtLineColor = if (debtCoverageRatio >= 1.0f) Color(0xFF00C853) else Color(0xFFFFB300)
                    if (debtLineEnd > 0f) {
                        drawLine(
                            color = debtLineColor,
                            start = Offset(0f, size.height - 3f),
                            end = Offset(debtLineEnd, size.height - 3f),
                            strokeWidth = 6f
                        )
                    }
                }

                Row(
                    modifier = Modifier.fillMaxWidth(),
                    horizontalArrangement = Arrangement.SpaceBetween,
                    verticalAlignment = Alignment.CenterVertically
                ) {
                    Column {
                        Text("REMAINING TODAY", style = MaterialTheme.typography.labelSmall, color = Color.Gray)
                        if (goalMet) {
                            Surface(
                                color = Color(0xFF00C853).copy(alpha = 0.2f),
                                shape = RoundedCornerShape(4.dp)
                            ) {
                                Text(
                                    text = "GOAL MET",
                                    modifier = Modifier.padding(horizontal = 8.dp, vertical = 4.dp),
                                    style = MaterialTheme.typography.headlineLarge,
                                    color = Color(0xFF00C853),
                                    fontWeight = FontWeight.Black
                                )
                            }
                        } else {
                            // THE ONE NUMBER: Significantly bigger and bolder
                            Text(
                                text = "$remainingToday",
                                style = MaterialTheme.typography.headlineLarge,
                                color = accentColor,
                                fontWeight = FontWeight.Black
                            )
                        }
                    }

                    Column(horizontalAlignment = Alignment.End) {
                        Text("RUNWAY", style = MaterialTheme.typography.labelSmall, color = Color.Gray)
                        Text("${stat.safebuf}D", style = MaterialTheme.typography.titleLarge, color = if (stat.safebuf < 3) Color.Red else Color(0xFF00C853), fontWeight = FontWeight.Black)
                    }
                }
            }

            Spacer(modifier = Modifier.height(16.dp))

            // The Lever (Interactive Radio Spots)
            Row(
                modifier = Modifier.fillMaxWidth(),
                horizontalArrangement = Arrangement.SpaceBetween,
                verticalAlignment = Alignment.CenterVertically
            ) {
                Text("SHIFT LEVER", style = MaterialTheme.typography.labelSmall, color = Color.Gray)
                Row {
                    listOf(1, 2, 3, 4, 5, 6, 7, 10).forEach { i ->
                        val isSelected = currentDisplayMultiplier.toInt() == i
                        Box(
                            modifier = Modifier
                                .padding(horizontal = 4.dp)
                                .size(32.dp) // Larger tap target
                                .background(
                                    if (isSelected) accentColor else Color(0xFF333333),
                                    RoundedCornerShape(6.dp)
                                )
                                .clickable(enabled = !surgicalUpdateInProgress) { 
                                    // 2. IMMEDIATE FEEDBACK: Update local state before network call
                                    localMultiplier = i.toDouble()
                                    onMultiplierChange(stat.name, i.toDouble()) 
                                },
                            contentAlignment = Alignment.Center
                        ) {
                            Text(
                                text = "${i}x",
                                style = MaterialTheme.typography.labelSmall,
                                color = if (isSelected) Color.Black else Color.Gray,
                                fontWeight = FontWeight.Bold
                            )
                        }
                    }
                }
            }
        }
    }
}



@Composable
fun SystemHealthScreen(
    auth: PocketIdAuthRepository,
    authState: AuthState,
    authResultLauncher: ActivityResultLauncher<Intent>,
    healthManager: HealthConnectManager,
    walkData: WalkDataSummary?,
    collectDistance: Boolean,
    onCollectDistanceChange: (Boolean) -> Unit,
    collectGpsRoutes: Boolean,
    onCollectGpsRoutesChange: (Boolean) -> Unit,
    onRequestForeground: () -> Unit,
    onRequestRoute: (String) -> Unit,
    onRequestBackground: () -> Unit,
    onGrantNotification: () -> Unit,
    onOpenSettings: () -> Unit,
    onOpenNotificationSettings: () -> Unit
) {
    Text(
        text = "SYSTEM HEALTH & AUTH",
        style = MaterialTheme.typography.titleMedium,
        color = Color.White,
        fontWeight = FontWeight.Bold
    )
    
    Spacer(modifier = Modifier.height(16.dp))

    // Diagnostics & Data Quality Section (Now in Settings)
    walkData?.let { data ->
        DiagnosticsSection(
            report = data.qualityReport,
            collectDistance = collectDistance,
            onCollectDistanceChange = onCollectDistanceChange,
            collectGpsRoutes = collectGpsRoutes,
            onCollectGpsRoutesChange = onCollectGpsRoutesChange,
            onOpenSourceApp = {
                // For now, this just opens Health Connect, but provides better labeling
                onOpenSettings()
            }
        )
    }

    Spacer(modifier = Modifier.height(24.dp))

    // Auth Status
    when (val state = authState) {
        is AuthState.Idle -> {
            IntegrationCard(
                name = "POCKET ID",
                status = "Disconnected",
                description = "Login required for cloud sync"
            )
            Spacer(modifier = Modifier.height(8.dp))
            Button(
                onClick = { auth.authenticateWithPasskey(authResultLauncher) },
                modifier = Modifier.fillMaxWidth()
            ) {
                Text("Sign In with Pocket ID")
            }
        }
        is AuthState.Error -> {
            IntegrationCard(
                name = "POCKET ID",
                status = if (state.isPermanent) "Auth Failed" else "Network Unavailable",
                description = state.message
            )
            Spacer(modifier = Modifier.height(8.dp))
            Button(
                onClick = { auth.authenticateWithPasskey(authResultLauncher) },
                modifier = Modifier.fillMaxWidth()
            ) {
                Text("Sign In with Pocket ID")
            }
        }
        AuthState.Loading -> CircularProgressIndicator()
        is AuthState.Authenticated -> {
            IntegrationCard(
                name = "POCKET ID",
                status = "Authenticated",
                description = "Identity & Access Management Active"
            )
            Spacer(modifier = Modifier.height(8.dp))
            OutlinedButton(
                onClick = { auth.signOut() },
                modifier = Modifier.fillMaxWidth()
            ) {
                Text("Sign Out (Keep Cache)")
            }
        }
    }

    Spacer(modifier = Modifier.height(24.dp))

    Text("PERMISSIONS", style = MaterialTheme.typography.labelSmall, color = Color.Gray)
    Spacer(modifier = Modifier.height(8.dp))

    val scope = rememberCoroutineScope()
    var hasForeground by remember { mutableStateOf(false) }
    var hasRoute by remember { mutableStateOf(false) }
    var hasBackground by remember { mutableStateOf(false) }
    var hasNotification by remember { mutableStateOf(true) }

    val context = LocalContext.current

    // PROACTIVE REFRESH: Check permissions whenever the screen is resumed 
    // (e.g. after returning from System Settings)
    val lifecycleOwner = androidx.lifecycle.compose.LocalLifecycleOwner.current
    DisposableEffect(lifecycleOwner) {
        val observer = LifecycleEventObserver { _, event ->
            if (event == Lifecycle.Event.ON_RESUME) {
                scope.launch {
                    hasForeground = healthManager.hasForegroundPermissions()
                    hasRoute = healthManager.hasRoutePermission()
                    hasBackground = healthManager.hasBackgroundPermission()
                    
                    if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                        hasNotification = androidx.core.content.ContextCompat.checkSelfPermission(
                            context, android.Manifest.permission.POST_NOTIFICATIONS
                        ) == android.content.pm.PackageManager.PERMISSION_GRANTED
                    }
                }
            }
        }
        lifecycleOwner.lifecycle.addObserver(observer)
        onDispose { lifecycleOwner.lifecycle.removeObserver(observer) }
    }

    LaunchedEffect(Unit) {
        hasForeground = healthManager.hasForegroundPermissions()
        hasRoute = healthManager.hasRoutePermission()
        hasBackground = healthManager.hasBackgroundPermission()
        
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            hasNotification = androidx.core.content.ContextCompat.checkSelfPermission(
                context, android.Manifest.permission.POST_NOTIFICATIONS
            ) == android.content.pm.PackageManager.PERMISSION_GRANTED
        }
    }

    if (!hasForeground) {
        PermissionCard(
            title = "Foreground Access",
            description = "Basic health data reading",
            buttonText = "Grant",
            onGrant = onRequestForeground,
            onOpenSettings = onOpenSettings
        )
    } else {
        IntegrationCard("HEALTH CONNECT", "Connected", "Basic telemetry active")
    }

    Spacer(modifier = Modifier.height(8.dp))

    if (!hasRoute) {
        val sessionId = walkData?.consentableSessionId
        PermissionCard(
            title = "Route Access",
            description = if (sessionId != null) {
                "Consent required for recent walk to read GPS route."
            } else {
                "No recent walks require consent. To enable routes:\n1. Record a walk in your fitness app with GPS on.\n2. Return here to grant consent."
            },
            buttonText = if (sessionId != null) "Grant" else "Check Settings",
            onGrant = {
                if (sessionId != null) {
                    onRequestRoute(sessionId)
                } else {
                    onOpenSettings()
                }
            },
            onOpenSettings = onOpenSettings,
            isWarning = sessionId != null // Only warn if we actually need consent and don't have it
        )
    } else {
        IntegrationCard("GPS ENGINE", "Active", "Outdoor route tracking enabled")
    }

    Spacer(modifier = Modifier.height(8.dp))

    if (!hasBackground) {
        PermissionCard(
            title = "Background Sync",
            description = "Automatic detection in pocket",
            buttonText = "Grant",
            onGrant = onRequestBackground,
            onOpenSettings = onOpenSettings,
            isWarning = true
        )
    } else {
        IntegrationCard("BACKGROUND WORKER", "Active", "Periodic heuristic polling enabled")
    }

    Spacer(modifier = Modifier.height(8.dp))

    if (!hasNotification && Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
        PermissionCard(
            title = "Notification Access",
            description = "Arabic Pressure & Urgent Nag system",
            buttonText = "Grant",
            onGrant = onGrantNotification,
            onOpenSettings = onOpenNotificationSettings,
            isWarning = true
        )
    } else {
        IntegrationCard("NAG ENGINE", "Armed", "Sovereign local notifications enabled")
    }
}

// --- Reusable UI Components ---

/** Three-state model for the MomentumVisualizer orb — testable without Compose. */
enum class MomentumOrbState { DEBT, STABLE, ALL_CLEAR }

/**
 * Merges fresh on-device Health Connect walk progress into the cloud aggregate status so the
 * dashboard immediately reflects a completed walk (>= 2000 steps or inferred walking session)
 * without waiting for a background cloud upload.
 */
fun reconcileLocalWalkStatus(
    aggregateStatus: com.mecris.go.sync.AggregateStatusResponseDto?,
    walkData: WalkDataSummary?
): com.mecris.go.sync.AggregateStatusResponseDto? {
    if (aggregateStatus == null) return null
    val localWalkSatisfied = walkData?.isWalkInferred == true || (walkData?.totalSteps ?: 0L) >= 2000L
    if (!localWalkSatisfied || aggregateStatus.components.walk) return aggregateStatus

    val updatedGoalsMet = (aggregateStatus.goals_met + 1).coerceAtMost(aggregateStatus.total_goals)
    return aggregateStatus.copy(
        goals_met = updatedGoalsMet,
        score = "$updatedGoalsMet/${aggregateStatus.total_goals}",
        all_clear = updatedGoalsMet >= aggregateStatus.total_goals,
        components = aggregateStatus.components.copy(walk = true)
    )
}

/** Calculates momentum value from aggregate status and walk data (matches Web parity). */
fun calculateMomentum(
    isFetching: Boolean,
    aggregateStatus: com.mecris.go.sync.AggregateStatusResponseDto?,
    walkData: WalkDataSummary?
): Float {
    if (isFetching) return 0.5f
    val effectiveStatus = reconcileLocalWalkStatus(aggregateStatus, walkData)
    if (effectiveStatus?.all_clear == true) return 1.0f

    val satisfiedCount = effectiveStatus?.goals_met ?: run {
        // Fallback when aggregate status is not yet available: evaluate walk heuristics
        val hasWalked = walkData?.isWalkInferred == true || (walkData?.totalSteps ?: 0L) >= 2000
        if (hasWalked) 1 else 0
    }
    val totalCount = effectiveStatus?.total_goals ?: 3
    val ratio = satisfiedCount.toFloat() / totalCount.toFloat()

    // >= 50% of goals satisfied (e.g. 2/3) produces 0.6f (STABLE / Green Orb)
    // < 50% produces 0.3f (DEBT / Red Orb)
    return if (ratio >= 0.5f) 0.6f else 0.3f
}

/** Pure function: derives orb state from momentum and all_clear flag. */
fun momentumOrbState(momentum: Float, isAllClear: Boolean): MomentumOrbState = when {
    isAllClear -> MomentumOrbState.ALL_CLEAR
    momentum > 0.5f -> MomentumOrbState.STABLE
    else -> MomentumOrbState.DEBT
}

@Composable
fun MomentumVisualizer(momentum: Float, isAllClear: Boolean = false, overrideColor: Color? = null) {
    val orbState = momentumOrbState(momentum, isAllClear)
    val infiniteTransition = rememberInfiniteTransition(label = "momentum")
    val pulseScale by infiniteTransition.animateFloat(
        initialValue = 0.8f,
        targetValue = 1.2f,
        animationSpec = infiniteRepeatable(animation = tween(2000, easing = LinearEasing), repeatMode = RepeatMode.Reverse),
        label = "pulse"
    )
    val rotation by infiniteTransition.animateFloat(
        initialValue = 0f,
        targetValue = 360f,
        animationSpec = infiniteRepeatable(animation = tween(10000, easing = LinearEasing), repeatMode = RepeatMode.Restart),
        label = "rotation"
    )
    val ring1Progress by infiniteTransition.animateFloat(
        initialValue = 0f,
        targetValue = 1f,
        animationSpec = infiniteRepeatable(animation = tween(3000, easing = LinearEasing), repeatMode = RepeatMode.Restart),
        label = "ring1"
    )
    val ring2Progress by infiniteTransition.animateFloat(
        initialValue = 0f,
        targetValue = 1f,
        animationSpec = infiniteRepeatable(animation = tween(3000, delayMillis = 1500, easing = LinearEasing), repeatMode = RepeatMode.Restart),
        label = "ring2"
    )

    val color1 = overrideColor ?: when (orbState) {
        MomentumOrbState.ALL_CLEAR -> Color(0xFFFFD600)
        MomentumOrbState.STABLE    -> Color(0xFF00C853)
        MomentumOrbState.DEBT      -> Color(0xFFFF1744)
    }
    val color2 = overrideColor?.copy(alpha = 0.5f) ?: when (orbState) {
        MomentumOrbState.ALL_CLEAR -> Color(0xFFFFA000)
        MomentumOrbState.STABLE    -> Color(0xFF2979FF)
        MomentumOrbState.DEBT      -> Color(0xFFFFEA00)
    }
    val ringColor = Color(0xFFFFD600)

    Box(modifier = Modifier.fillMaxSize()) {
        // Orb layer — rotates and pulses
        Canvas(modifier = Modifier.fillMaxSize().graphicsLayer(scaleX = pulseScale * (0.8f + momentum * 0.4f), scaleY = pulseScale * (0.8f + momentum * 0.4f), rotationZ = rotation)) {
            drawCircle(
                brush = Brush.radialGradient(colors = listOf(color1.copy(alpha = 0.8f), color2.copy(alpha = 0.2f), Color.Transparent), center = Offset(size.width / 2, size.height / 2), radius = size.width / 2),
                radius = size.width / 2,
                center = Offset(size.width / 2, size.height / 2)
            )
        }
        // Majesty Rings layer — non-rotating, shown only when all_clear
        if (isAllClear) {
            Canvas(modifier = Modifier.fillMaxSize()) {
                val baseRadius = size.minDimension / 2 * 0.6f
                val ring1Radius = baseRadius * (1f + ring1Progress * 0.8f)
                drawCircle(
                    color = ringColor.copy(alpha = (1f - ring1Progress) * 0.6f),
                    radius = ring1Radius,
                    center = center,
                    style = Stroke(width = 2.dp.toPx())
                )
                val ring2Radius = baseRadius * (1f + ring2Progress * 0.8f)
                drawCircle(
                    color = ringColor.copy(alpha = (1f - ring2Progress) * 0.6f),
                    radius = ring2Radius,
                    center = center,
                    style = Stroke(width = 2.dp.toPx())
                )
            }
        }
    }
}

@Composable
fun OdometerView(value: Double, label: String, symbol: String = "$", suffix: String = "", digitColor: Color = Color(0xFFFFD600), digits: Int = 7, decimalPlaces: Int = 2) {
    Column(modifier = Modifier.fillMaxWidth().padding(8.dp), horizontalAlignment = Alignment.CenterHorizontally) {
        Text(label, style = MaterialTheme.typography.labelSmall, color = Color.Gray)
        Spacer(modifier = Modifier.height(4.dp))
        Row(modifier = Modifier.background(Color.Black, RoundedCornerShape(4.dp)).padding(horizontal = 8.dp, vertical = 6.dp), verticalAlignment = Alignment.CenterVertically) {
            if (symbol.isNotEmpty()) {
                Text(symbol, color = Color.White, fontFamily = FontFamily.Monospace, fontSize = 18.sp, fontWeight = FontWeight.Bold)
                Spacer(modifier = Modifier.width(4.dp))
            }
            val totalLength = digits + (if (decimalPlaces > 0) 1 else 0)
            String.format("%0${totalLength}.${decimalPlaces}f", value).take(totalLength).forEach { char ->
                Box(modifier = Modifier.padding(horizontal = 1.dp).background(if (char == '.') Color.Transparent else Color(0xFF212121), RoundedCornerShape(2.dp)).padding(horizontal = 3.dp), contentAlignment = Alignment.Center) {
                    Text(char.toString(), color = if (char == '.') Color.White else digitColor, fontFamily = FontFamily.Monospace, fontSize = 24.sp, fontWeight = FontWeight.ExtraBold)
                }
            }
            if (suffix.isNotEmpty()) {
                Spacer(modifier = Modifier.width(4.dp))
                Text(suffix, color = Color.White, fontFamily = FontFamily.Monospace, fontSize = 18.sp, fontWeight = FontWeight.Bold)
            }
        }
    }
}

@Composable
fun IntegrationCard(name: String, status: String, description: String) {
    Surface(modifier = Modifier.fillMaxWidth().padding(vertical = 4.dp), color = Color(0xFF1E1E1E), shape = RoundedCornerShape(8.dp)) {
        Column(modifier = Modifier.padding(12.dp)) {
            Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                Text(name, style = MaterialTheme.typography.titleSmall, color = Color.White, fontWeight = FontWeight.Bold)
                Text(status, style = MaterialTheme.typography.labelSmall, color = Color(0xFF00C853))
            }
            Text(description, style = MaterialTheme.typography.bodySmall, color = Color.LightGray)
        }
    }
}

@Composable
fun LanguageForecastCard(name: String, today: Int, tomorrow: Int, next7Days: Int, dailyRate: Double, safebuf: Int, derailRisk: String, color: Color) {
    val riskColor = when (derailRisk.uppercase()) {
        "EMERGENCY" -> Color(0xFFFF1744) // Red
        "CAUTION" -> Color(0xFFFFD600)   // Yellow
        "OFF_TRACK" -> Color(0xFFFF9100) // Orange
        else -> Color(0xFF00C853)        // Green
    }

    // Prominence logic
    val isTomorrowUrgent = tomorrow > 0
    val is7DayUrgent = next7Days > (dailyRate * 7)
    
    val tomorrowAlpha = if (isTomorrowUrgent) 1.0f else 0.4f
    val next7Alpha = if (is7DayUrgent) 1.0f else 0.4f

    Surface(modifier = Modifier.fillMaxWidth(), color = Color(0xFF1E1E1E), shape = RoundedCornerShape(8.dp)) {
        Row(modifier = Modifier.padding(12.dp), horizontalArrangement = Arrangement.SpaceBetween, verticalAlignment = Alignment.CenterVertically) {
            Column {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Text(name, style = MaterialTheme.typography.labelLarge, color = color, fontWeight = FontWeight.Bold)
                    Spacer(modifier = Modifier.width(8.dp))
                    Surface(color = riskColor.copy(alpha = 0.2f), shape = RoundedCornerShape(4.dp)) {
                        Text(
                            text = derailRisk.uppercase(),
                            modifier = Modifier.padding(horizontal = 6.dp, vertical = 2.dp),
                            style = MaterialTheme.typography.labelSmall,
                            color = riskColor,
                            fontWeight = FontWeight.Bold
                        )
                    }
                }
                Text("Today: $today cards", style = MaterialTheme.typography.bodySmall, color = Color.Gray)
                Text("Runway: $safebuf days", style = MaterialTheme.typography.labelSmall, color = riskColor, fontWeight = FontWeight.Bold)
            }
            Column(horizontalAlignment = Alignment.End) {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    // Tomorrow Forecast
                    Column(horizontalAlignment = Alignment.End, modifier = Modifier.alpha(tomorrowAlpha)) {
                        Text("TOMORROW", style = MaterialTheme.typography.labelSmall, color = Color.Gray)
                        Text("+$tomorrow", style = MaterialTheme.typography.headlineSmall, color = Color.White, fontWeight = FontWeight.Black)
                    }
                    Spacer(modifier = Modifier.width(16.dp))
                    // 7-Day Forecast
                    Column(horizontalAlignment = Alignment.End, modifier = Modifier.alpha(next7Alpha)) {
                        Text("7 DAY", style = MaterialTheme.typography.labelSmall, color = Color.Gray)
                        Text("+$next7Days", style = MaterialTheme.typography.titleMedium, color = Color.White, fontWeight = FontWeight.Bold)
                    }
                }
            }
        }
    }
}

@Composable
fun DiagnosticsSection(
    report: DataQualityReport,
    collectDistance: Boolean,
    onCollectDistanceChange: (Boolean) -> Unit,
    collectGpsRoutes: Boolean,
    onCollectGpsRoutesChange: (Boolean) -> Unit,
    onOpenSourceApp: () -> Unit
) {
    // Determine if we should even show the card (only if issues exist or opt-outs are active)
    val hasDistanceIssue = report.issues.any { it.contains("distance", ignoreCase = true) } && collectDistance
    val hasGpsIssue = report.issues.any { it.contains("GPS", ignoreCase = true) } && collectGpsRoutes
    val isExcellent = !hasDistanceIssue && !hasGpsIssue

    Surface(
        modifier = Modifier.fillMaxWidth(),
        color = if (isExcellent) Color(0xFF1E1E1E) else Color(0xFF2D1616),
        shape = RoundedCornerShape(8.dp),
        border = if (isExcellent) null else androidx.compose.foundation.BorderStroke(1.dp, Color.Red)
    ) {
        Column(modifier = Modifier.padding(12.dp)) {
            Text(
                "DATA QUALITY & PRIVACY",
                style = MaterialTheme.typography.labelSmall,
                color = if (isExcellent) Color(0xFF00C853) else Color.Red,
                fontWeight = FontWeight.Bold
            )
            
            if (hasDistanceIssue || hasGpsIssue) {
                report.issues.forEach { issue ->
                    // Only show issues that haven't been "silenced" by opt-out
                    val isSilenced = (issue.contains("distance") && !collectDistance) || (issue.contains("GPS") && !collectGpsRoutes)
                    if (!isSilenced) {
                        Text("⚠️ $issue", style = MaterialTheme.typography.bodySmall, color = Color.White, modifier = Modifier.padding(top = 4.dp))
                    }
                }
                
                Spacer(modifier = Modifier.height(12.dp))
                Button(
                    onClick = onOpenSourceApp,
                    modifier = Modifier.fillMaxWidth(),
                    colors = ButtonDefaults.buttonColors(containerColor = Color.DarkGray)
                ) {
                    Text("CONFIGURE SOURCE APP", style = MaterialTheme.typography.labelSmall)
                }
            } else if (isExcellent && report.isExcellent) {
                Text("Status: Excellent", style = MaterialTheme.typography.bodySmall, color = Color.Gray, modifier = Modifier.padding(top = 4.dp))
            }

            Spacer(modifier = Modifier.height(12.dp))
            DataPreferenceRow("Collect Native Distance", collectDistance, onCollectDistanceChange)
            DataPreferenceRow("Collect GPS Routes", collectGpsRoutes, onCollectGpsRoutesChange)
        }
    }
}

@Composable
fun DataPreferenceRow(label: String, checked: Boolean, onCheckedChange: (Boolean) -> Unit) {
    Row(modifier = Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.SpaceBetween) {
        Text(label, style = MaterialTheme.typography.bodySmall, color = Color.White)
        Switch(checked = checked, onCheckedChange = onCheckedChange, colors = SwitchDefaults.colors(checkedThumbColor = Color(0xFF00E5FF)))
    }
}

@Composable
fun PermissionCard(title: String, description: String, buttonText: String, onGrant: () -> Unit, onOpenSettings: () -> Unit, isWarning: Boolean = false) {
    Card(colors = CardDefaults.cardColors(containerColor = if (isWarning) Color(0xFF332B00) else Color(0xFF330000)), modifier = Modifier.fillMaxWidth()) {
        Column(modifier = Modifier.padding(12.dp)) {
            Text(title, style = MaterialTheme.typography.titleSmall, color = Color.White)
            Text(description, style = MaterialTheme.typography.bodySmall, color = Color.LightGray)
            Row(modifier = Modifier.align(Alignment.End)) {
                if (buttonText != "Settings" && buttonText != "Check Settings") {
                    TextButton(onClick = onOpenSettings) { Text("Settings", color = Color.Gray) }
                }
                Button(onClick = onGrant) { Text(buttonText) }
            }
        }
    }
}

@Composable
fun MajestyCakeWidget(status: com.mecris.go.sync.AggregateStatusResponseDto?) {
    if (status == null) return

    val infiniteTransition = rememberInfiniteTransition(label = "majesty")
    val glowAlpha by infiniteTransition.animateFloat(
        initialValue = 0.3f,
        targetValue = 0.8f,
        animationSpec = infiniteRepeatable(
            animation = tween(1500, easing = LinearOutSlowInEasing),
            repeatMode = RepeatMode.Reverse
        ),
        label = "glow"
    )

    Surface(
        modifier = Modifier
            .fillMaxWidth()
            .padding(bottom = 16.dp),
        color = Color(0xFF121212),
        shape = RoundedCornerShape(16.dp),
        border = if (status.all_clear) 
            androidx.compose.foundation.BorderStroke(2.dp, Color(0xFFFFD600).copy(alpha = glowAlpha))
            else null
    ) {
        Column(
            modifier = Modifier.padding(16.dp),
            horizontalAlignment = Alignment.CenterHorizontally
        ) {
            if (status.all_clear) {
                Text(
                    text = "✨ THE MAJESTY CAKE ✨",
                    style = MaterialTheme.typography.titleMedium,
                    color = Color(0xFFFFD600),
                    fontWeight = FontWeight.Black,
                    letterSpacing = 2.sp
                )
                Spacer(modifier = Modifier.height(8.dp))
                // Majestic Cake Emoji with Glow
                Box(contentAlignment = Alignment.Center) {
                    Canvas(modifier = Modifier.size(80.dp)) {
                        drawCircle(
                            brush = Brush.radialGradient(
                                colors = listOf(Color(0xFFFFD600).copy(alpha = 0.4f), Color.Transparent),
                                center = center,
                                radius = size.minDimension / 1.5f
                            ),
                            radius = size.minDimension / 1.5f * glowAlpha
                        )
                    }
                    Text("🍰", fontSize = 48.sp)
                }
                Spacer(modifier = Modifier.height(8.dp))
                Text(
                    text = "ALL GOALS SATISFIED",
                    style = MaterialTheme.typography.labelSmall,
                    color = Color.White,
                    fontWeight = FontWeight.Bold
                )
            } else {
                Text(
                    text = "DAILY ACCOUNTABILITY",
                    style = MaterialTheme.typography.labelSmall,
                    color = Color.Gray,
                    letterSpacing = 1.sp
                )
                Spacer(modifier = Modifier.height(12.dp))
                
                // Progress Counter
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Text(
                        text = status.score,
                        style = MaterialTheme.typography.headlineMedium,
                        color = Color.White,
                        fontWeight = FontWeight.Black
                    )
                    Spacer(modifier = Modifier.width(16.dp))
                    
                    // Mini icons
                    GoalStatusIcon(label = "🚶", met = status.components.walk)
                    Spacer(modifier = Modifier.width(8.dp))
                    GoalStatusIcon(label = "🇦", met = status.components.arabic)
                    Spacer(modifier = Modifier.width(8.dp))
                    GoalStatusIcon(label = "🇬", met = status.components.greek)
                }
            }
        }
    }
}

@Composable
fun GoalStatusIcon(label: String, met: Boolean) {
    Surface(
        color = if (met) Color(0xFF004D40) else Color(0xFF333333),
        shape = RoundedCornerShape(4.dp),
        border = if (met) androidx.compose.foundation.BorderStroke(1.dp, Color(0xFF00C853)) else null
    ) {
        Box(modifier = Modifier.padding(4.dp), contentAlignment = Alignment.Center) {
            Text(
                text = label, 
                fontSize = 14.sp,
                modifier = Modifier.alpha(if (met) 1f else 0.4f)
            )
        }
    }
}

@Composable
fun ProfileSettingsScreen(
    context: android.content.Context, 
    manager: ProfilePreferencesManager,
    auth: PocketIdAuthRepository,
    syncApi: SyncServiceApi,
    aggregateStatus: com.mecris.go.sync.AggregateStatusResponseDto?,
    onLogOut: () -> Unit
) {
    val scope = rememberCoroutineScope()
    val fusedLocationClient = remember { LocationServices.getFusedLocationProviderClient(context) }

    var preferredSource by remember { mutableStateOf(manager.getPreferredHealthSource() ?: "") }
    var phoneNumber by remember { mutableStateOf(manager.getPhoneNumber() ?: "") }
    var beeminderUser by remember { mutableStateOf(manager.getBeeminderUser() ?: "") }
    var latitude by remember { mutableStateOf(manager.getLatitude() ?: "") }
    var longitude by remember { mutableStateOf(manager.getLongitude() ?: "") }
    var vacationUntil by remember { mutableStateOf(manager.getVacationModeUntil() ?: "") }
    var autoSync by remember { mutableStateOf(manager.isAutonomousSyncEnabled()) }
    var saveStatus by remember { mutableStateOf("") }

    var isPhoneVerified by remember(aggregateStatus?.phone_verified) { mutableStateOf(aggregateStatus?.phone_verified ?: false) }
    var showVerificationDialog by remember { mutableStateOf(false) }
    var verificationCode by remember { mutableStateOf("") }
    var isVerifying by remember { mutableStateOf(false) }

    val locationPermissionLauncher = rememberLauncherForActivityResult(
        ActivityResultContracts.RequestPermission()
    ) { isGranted ->
        if (isGranted) {
            try {
                fusedLocationClient.lastLocation.addOnSuccessListener { location ->
                    if (location != null) {
                        latitude = location.latitude.toString()
                        longitude = location.longitude.toString()
                        manager.setLatitude(latitude)
                        manager.setLongitude(longitude)
                        saveStatus = "Fetched from GPS"
                    } else {
                        saveStatus = "Location not available"
                    }
                }
            } catch (e: SecurityException) {
                saveStatus = "Permission denied"
            }
        } else {
            saveStatus = "Location permission required"
        }
    }

    Column {
        Text(
            text = "PROFILE SETTINGS",
            style = MaterialTheme.typography.titleMedium,
            color = Color.White,
            fontWeight = FontWeight.Bold
        )
        Spacer(modifier = Modifier.height(16.dp))

        Text("Sovereign Identity", color = Color.Gray, style = MaterialTheme.typography.labelSmall)
        Row(verticalAlignment = Alignment.CenterVertically) {
            OutlinedTextField(
                value = phoneNumber,
                onValueChange = { 
                    phoneNumber = it
                    isPhoneVerified = false 
                    manager.setPhoneNumber(it) // AUTO-SAVE
                },
                label = { Text("Phone Number (E.164)") },
                placeholder = { Text("+15551234567") },
                modifier = Modifier.weight(1f),
                singleLine = true,
                trailingIcon = {
                    if (isPhoneVerified) {
                        Icon(imageVector = Icons.Default.Check, contentDescription = "Verified", tint = Color.Green)
                    }
                }
            )
            if (!isPhoneVerified && phoneNumber.isNotEmpty()) {
                TextButton(onClick = {
                    scope.launch {
                        Log.i("ProfileSettings", "Requesting phone verification")
                        isVerifying = true
                        try {
                            val result = withTimeoutOrNull(15000) {
                                val token = auth.getAccessTokenSuspend()
                                if (token != null) {
                                    Log.i("ProfileSettings", "Token obtained, sending request")
                                    syncApi.requestPhoneVerification(
                                        "Bearer $token", 
                                        com.mecris.go.sync.PhoneVerificationRequestDto(phoneNumber.trim())
                                    )
                                } else {
                                    Log.e("ProfileSettings", "Token retrieval failed")
                                    null
                                }
                            }

                            if (result == null) {
                                Log.e("ProfileSettings", "Verification request TIMEOUT or Token Error")
                                saveStatus = "Timeout / Auth error"
                            } else if (result.isSuccessful) {
                                Log.i("ProfileSettings", "Verification request SUCCESS")
                                showVerificationDialog = true
                                saveStatus = "Verification code sent"
                            } else {
                                Log.w("ProfileSettings", "Verification request FAILED: ${result.code()} - ${result.errorBody()?.string()}")
                                saveStatus = "Request failed: ${result.code()}"
                            }
                        } catch (e: Exception) {
                            Log.e("ProfileSettings", "Verification request error: ${e.message}")
                            saveStatus = e.message ?: "Network error"
                        } finally {
                            isVerifying = false
                        }
                    }
                }, enabled = !isVerifying) {
                    Text(if (isVerifying) "..." else "VERIFY", color = Color(0xFF00E5FF))
                }
            }
        }
        
        if (showVerificationDialog) {
            AlertDialog(
                onDismissRequest = { showVerificationDialog = false },
                title = { Text("Verify Phone Number") },
                text = {
                    Column {
                        Text("Enter the 6-digit code sent to $phoneNumber", color = Color.LightGray)
                        Spacer(modifier = Modifier.height(8.dp))
                        OutlinedTextField(
                            value = verificationCode,
                            onValueChange = { if (it.length <= 6) verificationCode = it },
                            label = { Text("6-Digit Code") },
                            modifier = Modifier.fillMaxWidth(),
                            singleLine = true,
                            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number)
                        )
                    }
                },
                confirmButton = {
                    Button(onClick = {
                        scope.launch {
                            Log.i("ProfileSettings", "Confirming verification code: $verificationCode")
                            isVerifying = true
                            try {
                                val result = withTimeoutOrNull(15000) {
                                    val token = auth.getAccessTokenSuspend()
                                    if (token != null) {
                                        Log.i("ProfileSettings", "Token obtained, sending confirmation request")
                                        syncApi.confirmPhoneVerification(
                                            "Bearer $token", 
                                            com.mecris.go.sync.PhoneVerificationConfirmRequestDto(verificationCode.trim())
                                        )
                                    } else {
                                        Log.e("ProfileSettings", "Token retrieval failed")
                                        null
                                    }
                                }

                                if (result == null) {
                                    Log.e("ProfileSettings", "Confirmation TIMEOUT or Token Error")
                                    saveStatus = "Timeout / Auth error"
                                } else if (result.isSuccessful) {
                                    Log.i("ProfileSettings", "Verification SUCCESS")
                                    isPhoneVerified = true
                                    showVerificationDialog = false
                                    saveStatus = "Verified!"
                                } else {
                                    Log.w("ProfileSettings", "Verification FAILED: ${result.code()} - ${result.errorBody()?.string()}")
                                    saveStatus = "Invalid code (${result.code()})"
                                }
                            } catch (e: Exception) {
                                Log.e("ProfileSettings", "Verification confirmation error: ${e.message}")
                                saveStatus = e.message ?: "Network error"
                            } finally {
                                isVerifying = false
                            }
                        }
                    }, enabled = !isVerifying) {
                        Text(if (isVerifying) "..." else "CONFIRM")
                    }
                },
                dismissButton = {
                    TextButton(onClick = { showVerificationDialog = false }) {
                        Text("CANCEL")
                    }
                }
            )
        }
        
        Spacer(modifier = Modifier.height(8.dp))
        OutlinedTextField(
            value = beeminderUser,
            onValueChange = { 
                beeminderUser = it 
                manager.setBeeminderUser(it) // AUTO-SAVE
            },
            label = { Text("Beeminder Username") },
            modifier = Modifier.fillMaxWidth(),
            singleLine = true
        )

        Spacer(modifier = Modifier.height(16.dp))
        Text("Oracle Location (Solar/Weather)", color = Color.Gray, style = MaterialTheme.typography.labelSmall)
        Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = androidx.compose.foundation.layout.Arrangement.spacedBy(8.dp)) {
            OutlinedTextField(
                value = latitude,
                onValueChange = { 
                    latitude = it 
                    manager.setLatitude(it) // AUTO-SAVE
                },
                label = { Text("Lat") },
                modifier = Modifier.weight(1f),
                singleLine = true
            )
            OutlinedTextField(
                value = longitude,
                onValueChange = { 
                    longitude = it 
                    manager.setLongitude(it) // AUTO-SAVE
                },
                label = { Text("Lon") },
                modifier = Modifier.weight(1f),
                singleLine = true
            )
        }
        
        Row(modifier = Modifier.fillMaxWidth(), horizontalArrangement = androidx.compose.foundation.layout.Arrangement.spacedBy(8.dp)) {
            TextButton(
                onClick = { locationPermissionLauncher.launch(android.Manifest.permission.ACCESS_COARSE_LOCATION) },
                modifier = Modifier.weight(1f)
            ) {
                Text("SET FROM GPS 📍", color = Color(0xFF00E5FF))
            }

            if (latitude.isNotEmpty() && longitude.isNotEmpty()) {
                TextButton(
                    onClick = {
                        val intent = Intent(Intent.ACTION_VIEW, Uri.parse("geo:$latitude,$longitude?q=$latitude,$longitude(Oracle+Location)"))
                        context.startActivity(intent)
                    },
                    modifier = Modifier.weight(1f)
                ) {
                    Text("VIEW ON MAPS 🗺️", color = Color(0xFF42A5F5))
                }
            }
        }

        Spacer(modifier = Modifier.height(16.dp))
        Text("Narrative Sensitivity", color = Color.Gray, style = MaterialTheme.typography.labelSmall)
        OutlinedTextField(
            value = vacationUntil,
            onValueChange = { vacationUntil = it },
            label = { Text("Vacation Mode Until (ISO)") },
            placeholder = { Text("YYYY-MM-DD") },
            modifier = Modifier.fillMaxWidth(),
            singleLine = true
        )
        Text("Boarding mode: suppresses Boris/Fiona references.", style = MaterialTheme.typography.bodySmall, color = Color.Gray)

        Spacer(modifier = Modifier.height(16.dp))
        Row(verticalAlignment = Alignment.CenterVertically) {
            androidx.compose.material3.Switch(
                checked = autoSync,
                onCheckedChange = { autoSync = it }
            )
            Spacer(modifier = Modifier.width(8.dp))
            Column {
                Text("Autonomous Sync Consent", color = Color.White)
                Text("Allow cloud crons to sync on your behalf.", style = MaterialTheme.typography.bodySmall, color = Color.Gray)
            }
        }

        Spacer(modifier = Modifier.height(24.dp))
        Button(
            onClick = {
                // 1. Local save (immediate)
                manager.setPreferredHealthSource(preferredSource)
                manager.setPhoneNumber(phoneNumber)
                manager.setBeeminderUser(beeminderUser)
                manager.setLatitude(latitude)
                manager.setLongitude(longitude)
                manager.setVacationModeUntil(vacationUntil)
                manager.setAutonomousSyncEnabled(autoSync)
                saveStatus = "Saving..."

                // 2. Database persistence (async)
                scope.launch {
                    try {
                        val token = auth.getAccessTokenSuspend()
                        if (token != null) {
                            val req = com.mecris.go.sync.ProfileUpdateRequestDto(
                                phone_number = phoneNumber,
                                beeminder_user = beeminderUser,
                                latitude = latitude.toDoubleOrNull(),
                                longitude = longitude.toDoubleOrNull(),
                                vacation_mode_until = vacationUntil,
                                autonomous_sync_enabled = autoSync
                            )
                            val resp = syncApi.updateProfile("Bearer $token", req)
                            if (resp.isSuccessful) {
                                saveStatus = "Synced to Cloud ✅"
                            } else {
                                Log.e("ProfileSettings", "Cloud sync failed: ${resp.code()}")
                                saveStatus = "Local save only (Sync error)"
                            }
                        } else {
                            saveStatus = "Local save only (Auth error)"
                        }
                    } catch (e: Exception) {
                        Log.e("ProfileSettings", "Cloud sync exception: ${e.message}")
                        saveStatus = "Local save only (Network error)"
                    }
                }
            },
            modifier = Modifier.fillMaxWidth(),
            colors = androidx.compose.material3.ButtonDefaults.buttonColors(
                containerColor = Color(0xFF1B5E20),
                contentColor = Color.Black // HIGH CONTRAST
            )
        ) {
            Text("SAVE SETTINGS", fontWeight = FontWeight.Bold)
        }
        
        Spacer(modifier = Modifier.height(8.dp))
        Button(
            onClick = {
                auth.signOut()
                (context as? ComponentActivity)?.finish()
            },
            modifier = Modifier.fillMaxWidth(),
            colors = androidx.compose.material3.ButtonDefaults.buttonColors(
                containerColor = Color(0xFFC62828),
                contentColor = Color.White
            )
        ) {
            Text("LOG OUT (KEEP CACHE)", fontWeight = FontWeight.Bold)
        }

        Spacer(modifier = Modifier.height(8.dp))
        OutlinedButton(
            onClick = {
                manager.clearAll()
                auth.signOut()
                (context as? ComponentActivity)?.finish()
            },
            modifier = Modifier.fillMaxWidth(),
            colors = androidx.compose.material3.ButtonDefaults.outlinedButtonColors(contentColor = Color.Gray)
        ) {
            Text("WIPE ALL DATA & LOGOUT")
        }

        if (saveStatus.isNotEmpty()) {
            Spacer(modifier = Modifier.height(8.dp))
            Text(saveStatus, color = Color(0xFF00C853), modifier = Modifier.align(Alignment.CenterHorizontally))
        }
    }

    Spacer(modifier = Modifier.height(32.dp))

    com.mecris.go.BackendSelector(onBackendChanged = {
        // Re-initialize to pick up the new URL
        Toast.makeText(context, "Backend changed. Please restart the app.", Toast.LENGTH_LONG).show()
    })

    Spacer(modifier = Modifier.height(16.dp))

    Button(
        onClick = onLogOut,
        modifier = Modifier.fillMaxWidth(),
        colors = ButtonDefaults.buttonColors(containerColor = Color(0xFF6B0000))
    ) {
        Text("LOG OUT")
    }
}

@Composable
fun SovereignLabScreen(
    context: android.content.Context,
    manager: ProfilePreferencesManager,
    syncApi: SyncServiceApi,
    walkData: WalkDataSummary?,
    aggregateStatus: com.mecris.go.sync.AggregateStatusResponseDto?,
    auth: PocketIdAuthRepository
) {
    val scope = rememberCoroutineScope()
    val brain = remember { com.mecris.go.ai.SovereignBrain(context) }
    
    var weatherData by remember { mutableStateOf<com.mecris.go.sync.WeatherHeuristicResponseDto?>(null) }
    var narrativeResult by remember { mutableStateOf<com.mecris.go.ai.SovereignBrain.NarrativeResult?>(null) }
    var isThinking by remember { mutableStateOf(false) }
    var error by remember { mutableStateOf<String?>(null) }

    val requestedLat = manager.getLatitude()?.toDoubleOrNull() ?: 40.7128
    val requestedLon = manager.getLongitude()?.toDoubleOrNull() ?: -74.0060

    LaunchedEffect(Unit) {
        scope.launch {
            try {
                val resp = syncApi.getWeatherHeuristic(requestedLat, requestedLon)
                if (resp.isSuccessful) weatherData = resp.body()
                else error = "Auto-Weather FAILED: ${resp.code()}"
            } catch (e: Exception) {
                error = e.message
            }
        }
    }

    Column {
        Text(
            text = "SOVEREIGN BRAIN LAB 🧪",
            style = MaterialTheme.typography.titleMedium,
            color = Color.White,
            fontWeight = FontWeight.Bold
        )
        Spacer(modifier = Modifier.height(16.dp))

        // 1. Current Stats Block
        Text("RAW INPUT CONTEXT", style = MaterialTheme.typography.labelSmall, color = Color.Gray)
        Spacer(modifier = Modifier.height(8.dp))
        Card(
            colors = CardDefaults.cardColors(containerColor = Color(0xFF1A1A1B)),
            modifier = Modifier.fillMaxWidth()
        ) {
            Column(modifier = Modifier.padding(12.dp)) {
                Text("Steps: ${walkData?.totalSteps ?: 0} / 2000", color = Color.White)
                Text("Arabic: ${if (aggregateStatus?.components?.arabic == true) "✅ DONE" else "❌ DEBT"}", color = Color.White)
                Text("Greek: ${if (aggregateStatus?.components?.greek == true) "✅ DONE" else "❌ DEBT"}", color = Color.White)
                Text("Vacation Mode: ${aggregateStatus?.vacation_mode_until ?: "None"}", color = Color.White)
            }
        }

        Spacer(modifier = Modifier.height(16.dp))

        // 2. Weather Oracle Block
        Row(verticalAlignment = Alignment.CenterVertically) {
            Text("WEATHER ORACLE", style = MaterialTheme.typography.labelSmall, color = Color.Gray)
            Spacer(modifier = Modifier.weight(1f))
            TextButton(onClick = {
                scope.launch {
                    try {
                        val resp = syncApi.getWeatherHeuristic(requestedLat, requestedLon)
                        if (resp.isSuccessful) weatherData = resp.body()
                        else error = "Weather FAILED: ${resp.code()}"
                    } catch (e: Exception) {
                        error = e.message
                    }
                }
            }) {
                Text("REFETCH", color = Color(0xFF00E5FF))
            }
        }
        Card(
            colors = CardDefaults.cardColors(containerColor = Color(0xFF1A1A1B)),
            modifier = Modifier.fillMaxWidth()
        ) {
            Column(modifier = Modifier.padding(12.dp)) {
                if (weatherData != null) {
                    Text("Condition: ${weatherData!!.conditions} (${weatherData!!.description})", color = Color.White)
                    Text(com.mecris.go.sync.weatherTemperatureLine(weatherData!!.temperature), color = Color.White)
                    Text("Dark: ${weatherData!!.is_dark}", color = Color.White)
                    Text("Safe to Walk: ${weatherData!!.is_walk_appropriate}", color = Color.White)
                    
                    Spacer(modifier = Modifier.height(8.dp))
                    Text("REQUESTED LOCATION", style = MaterialTheme.typography.labelSmall, color = Color.Gray)
                    Text("Lat: $requestedLat, Lon: $requestedLon", color = Color.Gray, style = MaterialTheme.typography.bodySmall)

                    Spacer(modifier = Modifier.height(8.dp))
                    Text("DIAGNOSTICS (UTC)", style = MaterialTheme.typography.labelSmall, color = Color.Gray)
                    Text("Now: ${java.time.Instant.ofEpochSecond(weatherData!!.now_epoch)}", color = Color.Gray, style = MaterialTheme.typography.bodySmall)
                    Text("Data: ${java.time.Instant.ofEpochSecond(weatherData!!.data_ts)}", color = Color.Gray, style = MaterialTheme.typography.bodySmall)
                    Text("Rise: ${java.time.Instant.ofEpochSecond(weatherData!!.sunrise)}", color = Color.Gray, style = MaterialTheme.typography.bodySmall)
                    Text("Set: ${java.time.Instant.ofEpochSecond(weatherData!!.sunset)}", color = Color.Gray, style = MaterialTheme.typography.bodySmall)
                } else {
                    Text("No weather data loaded. REFETCH required for full LLM context.", color = Color(0xFFFFB74D), style = MaterialTheme.typography.bodySmall)
                    Spacer(modifier = Modifier.height(8.dp))
                    Text("REQUESTED LOCATION", style = MaterialTheme.typography.labelSmall, color = Color.Gray)
                    Text("Lat: $requestedLat, Lon: $requestedLon", color = Color.Gray, style = MaterialTheme.typography.bodySmall)
                }
            }
        }

        Spacer(modifier = Modifier.height(24.dp))

        // 3. LLM Interaction Block
        Text("LLM BRAIN (GEMMA-2B)", style = MaterialTheme.typography.labelSmall, color = Color.Gray)
        Spacer(modifier = Modifier.height(8.dp))
        
        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.spacedBy(8.dp)
        ) {
            val scenarios = listOf("ARABIC", "GREEK", "WALK")
            scenarios.forEach { scenario ->
                Button(
                    onClick = {
                        scope.launch {
                            isThinking = true
                            error = null
                            try {
                                val isSensitive = aggregateStatus?.vacation_mode_until != null
                                narrativeResult = brain.generateWithContext(
                                    targetGoal = scenario,
                                    isSensitive = isSensitive,
                                    weatherConditions = weatherData?.conditions,
                                    isDark = weatherData?.is_dark ?: false
                                )
                                if (narrativeResult == null) error = "Model not found on device!"
                            } catch (e: Exception) {
                                error = e.message
                            } finally {
                                isThinking = false
                            }
                        }
                    },
                    enabled = !isThinking,
                    modifier = Modifier.weight(1f),
                    colors = ButtonDefaults.buttonColors(
                        containerColor = if (scenario == "ARABIC") Color(0xFFFFD600) 
                                        else if (scenario == "GREEK") Color(0xFF00E5FF) 
                                        else Color(0xFF00C853),
                        contentColor = Color.Black
                    ),
                    contentPadding = PaddingValues(4.dp)
                ) {
                    Text(scenario, fontSize = 10.sp, fontWeight = FontWeight.Bold)
                }
            }
        }

        Spacer(modifier = Modifier.height(8.dp))

        Button(
            onClick = {
                scope.launch {
                    isThinking = true
                    error = null
                    try {
                        val isSensitive = aggregateStatus?.vacation_mode_until != null
                        val target = if (aggregateStatus?.components?.arabic == false) "ARABIC" 
                                     else if (aggregateStatus?.components?.walk == false) "WALK"
                                     else "GREEK"
                        
                        narrativeResult = brain.generateWithContext(
                            targetGoal = target,
                            isSensitive = isSensitive,
                            weatherConditions = weatherData?.conditions,
                            isDark = weatherData?.is_dark ?: false
                        )
                        if (narrativeResult == null) error = "Model not found on device!"
                    } catch (e: Exception) {
                        error = e.message
                    } finally {
                        isThinking = false
                    }
                }
            },
            enabled = !isThinking,
            modifier = Modifier.fillMaxWidth(),
            colors = ButtonDefaults.buttonColors(containerColor = Color.White.copy(alpha = 0.1f), contentColor = Color.White)
        ) {
            Text(if (isThinking) "AUTO-INFERENCE" else "RUN AUTO-HEURISTIC", fontSize = 12.sp)
        }

        if (error != null) {
            Text(error!!, color = Color.Red, style = MaterialTheme.typography.bodySmall)
        }

        if (narrativeResult != null) {
            Spacer(modifier = Modifier.height(16.dp))
            Text("LLM OUTPUT", color = Color(0xFF00C853), style = MaterialTheme.typography.labelSmall)
            Text(
                text = narrativeResult!!.nag,
                style = MaterialTheme.typography.bodyLarge,
                color = Color.White,
                fontWeight = FontWeight.Bold,
                modifier = Modifier.padding(vertical = 8.dp)
            )
            
            Spacer(modifier = Modifier.height(16.dp))
            Text("RAW PROMPT SENT TO GEMMA", style = MaterialTheme.typography.labelSmall, color = Color.Gray)
            Card(
                colors = CardDefaults.cardColors(containerColor = Color.Black),
                border = androidx.compose.foundation.BorderStroke(1.dp, Color.DarkGray),
                modifier = Modifier.fillMaxWidth()
            ) {
                Text(
                    text = narrativeResult!!.prompt,
                    color = Color(0xFF00C853),
                    style = MaterialTheme.typography.bodySmall,
                    modifier = Modifier.padding(12.dp),
                    fontFamily = androidx.compose.ui.text.font.FontFamily.Monospace
                )
            }
        }
        
        Spacer(modifier = Modifier.height(32.dp))
    }
}
