package com.mecris.go.health

import android.content.Context
import android.content.SharedPreferences
import android.util.Log
import androidx.work.ListenableWorker
import androidx.work.OneTimeWorkRequest
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import com.mecris.go.auth.PocketIdAuthRepository
import com.mecris.go.sync.AggregateComponentsDto
import com.mecris.go.sync.AggregateStatusResponseDto
import com.mecris.go.sync.HeartbeatResponseDto
import com.mecris.go.sync.HelixBalanceRequestDto
import com.mecris.go.sync.SyncResponse
import com.mecris.go.sync.SyncServiceApi
import com.mecris.go.sync.WalkDataSummaryDto
import com.google.gson.Gson
import io.mockk.*
import kotlinx.coroutines.runBlocking
import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Before
import org.junit.Test
import java.io.File
import java.time.Instant
import java.time.LocalDateTime
import java.time.ZoneId
import java.time.format.DateTimeFormatter

class CooperativeWorkerTest {
    private val context = mockk<Context>(relaxed = true)
    private val workerParams = mockk<WorkerParameters>(relaxed = true)
    private val syncApi = mockk<SyncServiceApi>()
    private val pocketIdAuth = mockk<PocketIdAuthRepository>()
    private val sharedPrefs = mockk<SharedPreferences>()
    private val prefsEditor = mockk<SharedPreferences.Editor>(relaxed = true)

    @Before
    fun setup() {
        mockkStatic(Log::class)
        every { Log.d(any(), any()) } returns 0
        every { Log.i(any(), any()) } returns 0
        every { Log.w(any(), any() as String) } returns 0
        every { Log.e(any(), any()) } returns 0

        every { context.getSharedPreferences("mecris_worker_state", Context.MODE_PRIVATE) } returns sharedPrefs
        every { sharedPrefs.edit() } returns prefsEditor
        // Chain builder calls back onto the same editor mock so chained
        // putLong(...).apply() calls are recorded on prefsEditor
        every { prefsEditor.putLong(any(), any()) } returns prefsEditor
        every { prefsEditor.putString(any(), any()) } returns prefsEditor
        every { prefsEditor.clear() } returns prefsEditor
        every { sharedPrefs.getString("last_synced_day", "") } returns ""
        every { sharedPrefs.getLong("last_step_count", 0L) } returns 0L
        every { sharedPrefs.getString("last_step_day", "") } returns ""
        every { sharedPrefs.getLong("last_cloud_sync_trigger", 0L) } returns 0L
        // Battery diet (task 000622): helix doorbell throttle state
        every { sharedPrefs.getLong("last_helix_request", 0L) } returns 0L
        // #395: the previous run's status, sent with the heartbeat
        every { sharedPrefs.getString("last_run_status", null) } returns null

        // Nag cooldown state: nothing sent yet, no LATER/START
        every { sharedPrefs.getLong("last_arabic_nag_timestamp", 0L) } returns 0L
        every { sharedPrefs.getLong("last_walk_nag_timestamp", 0L) } returns 0L
        every { sharedPrefs.getLong("last_greek_nag_timestamp", 0L) } returns 0L
        every { sharedPrefs.getLong("global_last_nag_timestamp", 0L) } returns 0L
        every { sharedPrefs.getLong(WalkSuppression.PREF_KEY, 0L) } returns 0L

        // Debt evaluation is aggregate-status-only now; default to all-clear so no
        // nag work is enqueued unless a test explicitly puts a goal in debt.
        coEvery { syncApi.getAggregateStatus(any()) } returns retrofit2.Response.success(
            aggregateStatus(arabic = true, walk = true, greek = true)
        )
        coEvery { syncApi.requestHelixBalanceSync(any()) } returns retrofit2.Response.success(
            HelixBalanceRequestDto(status = "ok", requested = true, last_balance = null, last_reading_ts = null)
        )

        coEvery { pocketIdAuth.getAccessTokenSuspend() } returns "fake_token"
    }

    @After
    fun tearDown() {
        unmockkAll()
    }

    private fun aggregateStatus(arabic: Boolean, walk: Boolean, greek: Boolean) =
        AggregateStatusResponseDto(
            score = if (arabic && walk && greek) "complete" else "partial",
            goals_met = listOf(arabic, walk, greek).count { it },
            total_goals = 3,
            all_clear = arabic && walk && greek,
            components = AggregateComponentsDto(walk = walk, arabic = arabic, greek = greek),
            vacation_mode_until = null
        )

    // --- #368: the cloud cron owns trigger-reminders and cloud-sync ---
    // Whatever the heartbeat says about the MCP server (dark, active, or the field
    // missing, which is what Spin actually sends), the phone never calls either.

    private fun heartbeatFromSpinContract(): HeartbeatResponseDto =
        Gson().fromJson(
            File("../../contracts/spin_heartbeat_response.json").readText(),
            HeartbeatResponseDto::class.java
        )

    // The trigger routes no longer exist on SyncServiceApi (SpinContractTest pins
    // that). At quiet hours the heartbeat must be the worker's only Spin call.
    private fun assertNoCloudWork() {
        coVerify(exactly = 1) { syncApi.sendHeartbeat(any(), any()) }
        confirmVerified(syncApi)
        verify(exactly = 0) { prefsEditor.putLong("last_cloud_sync_trigger", any()) }
    }

        @Test
        fun `worker never triggers cloud sync or reminders when MCP is dark`() = runBlocking {
        coEvery { syncApi.sendHeartbeat(any(), any()) } returns retrofit2.Response.success(
            HeartbeatResponseDto("ok", mcp_server_active = false)
        )

        WalkHeuristicsWorker(context, workerParams, pocketIdAuth, syncApi, etHourOverride = 3).doWork()

        assertNoCloudWork()
        }

        @Test
        fun `worker never triggers cloud sync or reminders when MCP is active`() = runBlocking {
        coEvery { syncApi.sendHeartbeat(any(), any()) } returns retrofit2.Response.success(
            HeartbeatResponseDto("ok", mcp_server_active = true)
        )

        WalkHeuristicsWorker(context, workerParams, pocketIdAuth, syncApi, etHourOverride = 3).doWork()

        assertNoCloudWork()
        }

        @Test
        fun `worker never triggers cloud sync or reminders when heartbeat omits mcp_server_active`() = runBlocking {
        // Spin's real /heartbeat body has no mcp_server_active field.
        coEvery { syncApi.sendHeartbeat(any(), any()) } returns retrofit2.Response.success(
            heartbeatFromSpinContract()
        )

        WalkHeuristicsWorker(context, workerParams, pocketIdAuth, syncApi, etHourOverride = 3).doWork()

        assertNoCloudWork()
        }

    // --- Battery diet (task 000622): helix doorbell throttle ---

        @Test
        fun `helix balance requested when interval elapsed during day`() = runBlocking {
        every { sharedPrefs.getLong("last_helix_request", 0L) } returns System.currentTimeMillis() - 2 * 60 * 60 * 1000L
        coEvery { syncApi.sendHeartbeat(any(), any()) } returns retrofit2.Response.success(
            HeartbeatResponseDto("ok", mcp_server_active = true)
        )

        val worker = WalkHeuristicsWorker(context, workerParams, pocketIdAuth, syncApi, etHourOverride = 12)

        worker.doWork()

        coVerify(exactly = 1) { syncApi.requestHelixBalanceSync(any()) }
        verify { prefsEditor.putLong("last_helix_request", any()) }
        }

        @Test
        fun `helix balance request throttled within the hour`() = runBlocking {
        every { sharedPrefs.getLong("last_helix_request", 0L) } returns System.currentTimeMillis() - 10 * 60 * 1000L
        coEvery { syncApi.sendHeartbeat(any(), any()) } returns retrofit2.Response.success(
            HeartbeatResponseDto("ok", mcp_server_active = true)
        )

        val worker = WalkHeuristicsWorker(context, workerParams, pocketIdAuth, syncApi, etHourOverride = 12)

        worker.doWork()

        coVerify(exactly = 0) { syncApi.requestHelixBalanceSync(any()) }
        }

    // --- Battery diet (task 000622): quiet hours gate ---

        @Test
        fun `nag phase and helix request skipped during quiet hours`() = runBlocking {
        coEvery { syncApi.sendHeartbeat(any(), any()) } returns retrofit2.Response.success(
            HeartbeatResponseDto("ok", mcp_server_active = true)
        )

        val worker = WalkHeuristicsWorker(context, workerParams, pocketIdAuth, syncApi, etHourOverride = 3)

        worker.doWork()

        coVerify(exactly = 0) { syncApi.getAggregateStatus(any()) }
        coVerify(exactly = 0) { syncApi.requestHelixBalanceSync(any()) }
        }

        @Test
        fun `nag phase checks aggregate during the day and no longer polls languages`() = runBlocking {
        coEvery { syncApi.sendHeartbeat(any(), any()) } returns retrofit2.Response.success(
            HeartbeatResponseDto("ok", mcp_server_active = true)
        )

        val worker = WalkHeuristicsWorker(context, workerParams, pocketIdAuth, syncApi, etHourOverride = 12)

        worker.doWork()

        coVerify(exactly = 1) { syncApi.getAggregateStatus(any()) }
        coVerify(exactly = 0) { syncApi.getLanguages(any()) }
        }

    // Runs one midday-or-later pass and returns how many delayed nags it enqueued.
    private fun nagsEnqueued(at: LocalDateTime, arabic: Boolean, walk: Boolean, greek: Boolean): Int = runBlocking {
        mockkObject(WorkManager.Companion)
        val workManager = mockk<WorkManager>(relaxed = true)
        every { WorkManager.getInstance(any()) } returns workManager
        var enqueued = 0
        every {
            workManager.enqueueUniqueWork(eq("DelayedNagWork"), any(), any<OneTimeWorkRequest>())
        } answers { enqueued++; mockk(relaxed = true) }

        coEvery { syncApi.sendHeartbeat(any(), any()) } returns retrofit2.Response.success(
            HeartbeatResponseDto("ok", mcp_server_active = true)
        )
        coEvery { syncApi.getAggregateStatus(any()) } returns retrofit2.Response.success(
            aggregateStatus(arabic = arabic, walk = walk, greek = greek)
        )
        WalkHeuristicsWorker(
            context, workerParams, pocketIdAuth, syncApi,
            etHourOverride = at.hour, localNowOverride = at
        ).doWork()
        enqueued
    }

    private val noon = LocalDateTime.of(2026, 12, 21, 12, 0)

    private fun lastNag(at: LocalDateTime, vararg keys: String) {
        val ms = at.atZone(ZoneId.systemDefault()).toInstant().toEpochMilli()
        keys.forEach { every { sharedPrefs.getLong(it, 0L) } returns ms }
    }

        @Test
        fun `goal debt detected from aggregate components enqueues nag work`() {
        assertEquals(1, nagsEnqueued(noon, arabic = false, walk = true, greek = true))
        }

    // --- Neon compute: a delayed nag re-reads aggregate-status 5-35 minutes later, which
    // wakes the database again. Don't schedule one the cooldown is sure to drop. ---

        @Test
        fun `no nag is scheduled while the cooldown outlasts the delay`() {
        lastNag(noon.minusHours(1), "global_last_nag_timestamp", "last_arabic_nag_timestamp")
        assertEquals(0, nagsEnqueued(noon, arabic = false, walk = false, greek = false))
        }

        @Test
        fun `a cooldown that ends before the nag runs still schedules it`() {
        // Ends at 12:04; the shortest delay is 5 minutes.
        lastNag(noon.minusHours(4).plusMinutes(4), "global_last_nag_timestamp", "last_arabic_nag_timestamp")
        assertEquals(1, nagsEnqueued(noon, arabic = false, walk = true, greek = true))
        }

        @Test
        fun `no nag is scheduled for Greek debt alone before its evening window`() {
        assertEquals(0, nagsEnqueued(noon, arabic = true, walk = true, greek = false))
        }

        @Test
        fun `a walk in cooldown still schedules when the Greek fallback could fire`() {
        val evening = noon.withHour(18)
        lastNag(evening.minusHours(2), "global_last_nag_timestamp", "last_walk_nag_timestamp")
        assertEquals(1, nagsEnqueued(evening, arabic = true, walk = false, greek = false))
        }

        @Test
        fun `a walk put off with LATER schedules nothing when Greek cannot fire`() {
        val until = noon.plusHours(3).atZone(ZoneId.systemDefault()).toInstant().toEpochMilli()
        every { sharedPrefs.getLong(WalkSuppression.PREF_KEY, 0L) } returns until
        assertEquals(0, nagsEnqueued(noon, arabic = true, walk = false, greek = true))
        }

    // --- Stale step count: the +500 "significant increase" test compared today's steps
    // with the last count uploaded on ANY day. After a 5,480-step day, the next day's
    // steps went unreported until a walk was inferred (seen live 2026-12-21: 925 steps). ---

    private val todayEt: String = DateTimeFormatter.ISO_LOCAL_DATE
        .withZone(ZoneId.of(WorkerPolicy.WORKER_TIMEZONE)).format(Instant.now())

    // Runs one quiet-hours pass with [steps] read from Health Connect (no walk inferred)
    // and returns the uploaded step counts.
    private fun stepsUploaded(steps: Long): List<Int> = runBlocking {
        val health = mockk<HealthConnectManager>()
        coEvery { health.hasForegroundPermissions() } returns true
        coEvery { health.hasBackgroundPermission() } returns true
        coEvery { health.fetchRecentWalkData() } returns WalkDataSummary(
            totalSteps = steps, totalDistanceMeters = steps * 0.66, distanceSource = "test",
            walkingSessionsCount = 0, hasExerciseRoutes = false, routePointCount = 0,
            isWalkInferred = false, startTime = Instant.now(), consentableSessionId = null
        )
        coEvery { syncApi.sendHeartbeat(any(), any()) } returns retrofit2.Response.success(
            HeartbeatResponseDto("ok", mcp_server_active = true)
        )
        val uploads = mutableListOf<WalkDataSummaryDto>()
        coEvery { syncApi.uploadWalk(any(), capture(uploads)) } returns retrofit2.Response.success(
            SyncResponse(status = "success", message = "Walk ingested")
        )
        WalkHeuristicsWorker(
            context, workerParams, pocketIdAuth, syncApi,
            etHourOverride = 3, injectedHealthManager = health
        ).doWork()
        uploads.map { it.step_count }
    }

        @Test
        fun `today's steps upload even when an earlier day's count was higher`() {
        every { sharedPrefs.getLong("last_step_count", 0L) } returns 5480L
        every { sharedPrefs.getString("last_step_day", "") } returns "2026-12-19"
        assertEquals(listOf(925), stepsUploaded(925))
        verify { prefsEditor.putString("last_step_day", todayEt) }
        }

        @Test
        fun `a count saved before the day was recorded is not trusted`() {
        // Installs from before this fix have last_step_count but no last_step_day.
        every { sharedPrefs.getLong("last_step_count", 0L) } returns 5480L
        assertEquals(listOf(925), stepsUploaded(925))
        }

        @Test
        fun `a small increase on the same day still waits`() {
        every { sharedPrefs.getLong("last_step_count", 0L) } returns 900L
        every { sharedPrefs.getString("last_step_day", "") } returns todayEt
        assertEquals(emptyList<Int>(), stepsUploaded(925))
        }

        @Test
        fun `a new day with few steps uploads nothing yet`() {
        every { sharedPrefs.getLong("last_step_count", 0L) } returns 5480L
        every { sharedPrefs.getString("last_step_day", "") } returns "2026-12-19"
        assertEquals(emptyList<Int>(), stepsUploaded(300))
        }


    // --- #395: the heartbeat reports what the previous run did ---

        @Test
        fun `heartbeat carries the previous run's status and the run saves its own`() = runBlocking {
        every { sharedPrefs.getString("last_run_status", null) } returns "run 13:05 ET: success (auth,hb)"
        val sent = slot<com.mecris.go.sync.HeartbeatRequestDto>()
        coEvery { syncApi.sendHeartbeat(any(), capture(sent)) } returns retrofit2.Response.success(
            HeartbeatResponseDto("ok", mcp_server_active = true)
        )

        WalkHeuristicsWorker(context, workerParams, pocketIdAuth, syncApi, etHourOverride = 3).doWork()

        assertEquals("run 13:05 ET: success (auth,hb)", sent.captured.last_status)
        verify { prefsEditor.putString("last_run_status", match { it.startsWith("run ") && it.contains(" ET: ") && it.contains("hb") }) }
        }
}

