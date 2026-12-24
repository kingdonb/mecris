# Let Hermes Tell You

**Date:** 2026-12-23
**Author:** Claude (Opus 5.6) & Kingdon
**Tags:** [flux, flux-retro, hermes, kubernetes, webhooks, telegram]
**Summary:** Flux already notices when software you run has a new version. Two small Flux objects, one script and one Hermes route turn that into a sentence on your phone. Here is the path from zero, and what we have not tested yet.

---

New versions come out all the time, and most of us find out by remembering to look. You open a releases page for some other reason and learn that you are four versions behind.

If you run [Flux](https://fluxcd.io/flux/) with its image controllers, something in your cluster is already looking. An `ImageRepository` lists the tags of an image, an `ImagePolicy` picks one, and each time the pick changes Flux records an event:

```text
Latest image tag for ghcr.io/stefanprodan/podinfo resolved to 6.17.0 (previously ghcr.io/stefanprodan/podinfo:6.5.0)
```

That is the news. It only needs somewhere to go:

```text
ImagePolicy picks a new version
  -> Flux Alert + Provider      send the event
  -> Hermes webhook             checks a shared token
  -> version_event.py           turns the event into facts, or stays silent
  -> a model                    writes one or two sentences
  -> Telegram                   you read them
```

Flux calls the agent; the agent does not go looking. For this job, [Hermes](https://github.com/NousResearch/hermes-agent) needs no access to your cluster at all.

**Before you start:** this is how ours is set up. Nobody has yet followed these steps from scratch on a fresh cluster and a fresh Hermes. If one is wrong, [tell us](https://github.com/kingdonb/mecris/issues) or correct this post.

## 1. Flux, with its image controllers

You need Flux deploying from a Git repository, plus two controllers that are optional and often missing:

```bash
kubectl -n flux-system get deploy image-reflector-controller image-automation-controller
```

If they are not there and you used `flux bootstrap`, run your bootstrap command again with two more flags:

```bash
flux bootstrap github --owner=your-user --repository=your-repo --branch=main --path=your/path \
  --components-extra=image-reflector-controller,image-automation-controller \
  --read-write-key
```

`--read-write-key` lets Flux's deploy key push, which the next step needs. For the Flux Operator and `flux install`, see [Prepare Flux](https://github.com/kingdonb/flux-retro/blob/main/docs/install.md#prepare-flux).

## 2. Something to track

You can write an `ImageRepository` and an `ImagePolicy` by hand. [flux-retro](https://github.com/kingdonb/flux-retro) is a dashboard that makes them for you. It calls itself vibe coded, a theatrical prop, and training wheels, and it means it: don't plan around it being maintained. [Doing it without flux-retro](https://github.com/kingdonb/flux-retro/blob/main/docs/without-flux-retro.md) shows the same objects by hand, and its author calls that the better way.

For a [first look](https://github.com/kingdonb/flux-retro/blob/main/docs/install.md#a-first-look), with no login:

```bash
helm install flux-retro oci://ghcr.io/kingdonb/flux-retro/chart \
  --namespace flux-retro --create-namespace \
  --set insecureNoAuth=true
kubectl -n flux-retro rollout status deploy/flux-retro
kubectl -n flux-retro port-forward deploy/flux-retro 9080:9080
```

Open <http://localhost:9080>. The port-forward is the only way in, and anyone who can open one acts with flux-retro's full access, so treat this as a look around and not a permanent installation.

The **Setup** page checks what is missing and shows the fix. Then, on **Deploy**, open a workload and choose **Track only**. That commits an annotation to your Git repository, and flux-retro makes the `ImagePolicy`. Tracking changes no versions. To see what you have, and in which namespaces:

```bash
flux get image policy -A
```

## 3. If a chat message is enough, stop here

Flux can post to Slack, Discord or Telegram by itself. No Hermes, no model. This is Discord:

```bash
kubectl -n flux-system create secret generic discord-webhook \
  --from-literal=address='https://discord.com/api/webhooks/...'
```

```yaml
apiVersion: notification.toolkit.fluxcd.io/v1
kind: Provider
metadata:
  name: new-versions
  namespace: flux-system
spec:
  type: discord
  secretRef:
    name: discord-webhook
```

Slack and Telegram differ by a few fields, listed in the [Provider reference](https://fluxcd.io/flux/components/notification/providers/). Add the Alert from step 5, with its `providerRef` set to `new-versions`, and you are done. You will get Flux's own wording, including a message for each newly tracked row.

The rest is for people who have a Hermes, or want one, and would like it to do the telling.

## 4. Get Hermes ready to listen

We assume Hermes runs in your cluster and can already message you on Telegram, with a home channel set. **Replace every name that starts with `your-`.** The `/opt/data` paths, the `hermes` user and `/command/s6-setuidgid` are from our deployment and may differ in yours.

**Turn on the webhook listener** in Hermes's `config.yaml`, then restart it:

```yaml
platforms:
  webhook:
    enabled: true
    extra:
      port: 8644
```

There is also a `WEBHOOK_ENABLED` variable. We use the config because the `hermes webhook` command reads only that, and otherwise says the platform is disabled.

**Give it a Service, and let in only Flux's notification-controller:**

```yaml
apiVersion: v1
kind: Service
metadata:
  name: hermes-webhook
  namespace: your-hermes-namespace
spec:
  selector:
    app.kubernetes.io/name: your-hermes-label
  ports:
    - name: webhook
      port: 8644
      targetPort: 8644
---
apiVersion: networking.k8s.io/v1
kind: NetworkPolicy
metadata:
  name: hermes-webhook-from-flux
  namespace: your-hermes-namespace
spec:
  podSelector:
    matchLabels:
      app.kubernetes.io/name: your-hermes-label
  policyTypes: [Ingress]
  ingress:
    - from:
        - namespaceSelector:
            matchLabels:
              kubernetes.io/metadata.name: flux-system
          podSelector:
            matchLabels:
              app: notification-controller
      ports:
        - port: 8644
          protocol: TCP
```

Careful: if no other NetworkPolicy selects your Hermes pod, this one also closes its other ports to the rest of the cluster. Ours has a second policy that admits its web app.

**Copy the script, and create the folder it remembers things in.** [`version_event.py`](https://github.com/urmanac/chudmax-mcp/blob/main/tools/hermes/version_event.py) keeps the last version it told you about in `/opt/data/repo-read/version-state.json`. It does not create that folder. Without it the script fails, Hermes drops the event, and you hear nothing. So make the folder first, as the user Hermes runs as:

```bash
curl -fsSLO https://raw.githubusercontent.com/urmanac/chudmax-mcp/main/tools/hermes/version_event.py

kubectl -n your-hermes-namespace exec deploy/your-hermes -c your-container -- \
  /command/s6-setuidgid hermes mkdir -p /opt/data/scripts /opt/data/repo-read

kubectl -n your-hermes-namespace exec -i deploy/your-hermes -c your-container -- \
  /command/s6-setuidgid hermes sh -c 'cat > /opt/data/scripts/version_event.py' < version_event.py
```

Take only that script. Its neighbours, `daily_brief.py` and `upstream_event.py`, are written for our own mirror, repositories and tickets.

**Create the route, and give both ends the same token.** Do this before the Alert exists: until there is a route, Hermes answers Flux with an error and the event is lost. The text after `--prompt` is the whole [prompt we use](https://github.com/urmanac/chudmax-mcp/blob/main/tools/hermes/prompts/flux-version-news.txt), and `{facts}` is filled in from the script:

```bash
T=$(openssl rand -hex 32)

kubectl -n flux-system create secret generic hermes-webhook-token \
  --from-literal=headers="X-Gitlab-Token: $T"

printf '%s' "$T" | kubectl -n your-hermes-namespace exec -i deploy/your-hermes -c your-container -- \
  /command/s6-setuidgid hermes sh -c 'HOME=/opt/data/home hermes webhook subscribe flux-version-news \
    --signature gitlab --secret "$(cat)" --script version_event.py --deliver telegram \
    --description "Flux: a new version of something we track" \
    --prompt "Flux has found a new version of something that runs on the cluster. A script gathered these facts; add nothing to them and use no tools.

{facts}

Write one or two sentences for the human: what has a new version, from which to which, and whether it is a patch, minor or major version. If the facts say it may be outside the range, say so. Never call it a security fix: the facts do not say. Do not say it is installed."'

unset T
```

GitLab is not involved. Flux can send a fixed header, and Hermes's `gitlab` scheme compares the `X-Gitlab-Token` header with the route's secret, so that is where the two meet.

**Test this half with a made-up event:**

```bash
kubectl -n your-hermes-namespace exec deploy/your-hermes -c your-container -- \
  /command/s6-setuidgid hermes env HOME=/opt/data/home hermes webhook test flux-version-news \
  --payload '{"involvedObject":{"kind":"ImagePolicy","namespace":"test","name":"demo"},"message":"Latest image tag for example.com/demo resolved to 1.1.0 (previously example.com/demo:1.0.0)"}'
```

A message should arrive on Telegram. If the response says `"status": "ignored"` with `"reason": "script"`, the script failed, was not found, or had nothing to say. Check the folder first. The script also tells you about each version only once, so raise the numbers to test again.

## 5. Connect Flux

The Provider says where to send. The Alert says what. Keep both, and the token's Secret, in one namespace:

```yaml
apiVersion: notification.toolkit.fluxcd.io/v1
kind: Provider
metadata:
  name: hermes-versions
  namespace: flux-system
spec:
  type: generic
  address: http://hermes-webhook.your-hermes-namespace.svc.cluster.local:8644/webhooks/flux-version-news
  secretRef:
    name: hermes-webhook-token
---
apiVersion: notification.toolkit.fluxcd.io/v1
kind: Alert
metadata:
  name: tracked-versions
  namespace: flux-system
spec:
  providerRef:
    name: hermes-versions
  eventSeverity: info
  eventSources:
    - kind: ImagePolicy
      name: "*"
      namespace: flux-system
      matchLabels:
        app.kubernetes.io/managed-by: flux-retro
    - kind: ImagePolicy
      name: "*"
      namespace: your-app-namespace
      matchLabels:
        app.kubernetes.io/managed-by: flux-retro
  inclusionList:
    - "Latest image tag"
```

If you wrote your policies by hand, leave out `matchLabels`. Commit this where Flux applies it. Three things to know:

- **Each namespace needs its own `eventSources` entry.** `"*"` means every policy in one namespace, not in all of them.
- **Flux may refuse to look across namespaces.** If it runs with `--no-cross-namespace-refs=true`, each namespace needs its own Alert and Provider, and a copy of the Secret.
- **Tracking something new is not a test.** Its first event has no "previously" in it, and the script ignores those on purpose. Otherwise, tracking twenty things would send you twenty messages.

The made-up event in step 4 went straight to Hermes, so it did not test the Provider, the Alert or the NetworkPolicy. The first real release does that. [Hearing about a new version](https://github.com/kingdonb/flux-retro/blob/main/docs/hearing-about-updates.md) has more about the event, including what changes if you run images from your own mirror.

## What has worked so far

Our general route, the one described here, carried its first real release on the evening of December 23, our time: flux-retro 0.3.3. Flux announced it at 02:49:13 UTC on December 24, and the agent's message went out 14 seconds later.

It got one thing wrong. It said the version "may be outside the range this row follows", and it was inside. flux-retro can make two policies for a row, one for its range and one for the newest version of all. Both had picked 0.3.3 at the same moment, and our script believed whichever event came first. [We changed it](https://github.com/urmanac/chudmax-mcp/pull/104) so that the row's own policy speaks first. If you copied `version_event.py` before that change, copy it again.

Its older sibling, a route that watches only for Hermes itself, had already worked for real that day. Upstream pushed Hermes v1.1.0 to Docker Hub at 20:37:42 UTC, and by 20:41:38 Flux had posted it to the agent. Four minutes was luck: that check runs every 30 minutes.

## Then a person decides

Being told is not being upgraded. On a row that is only tracked, nothing changes until someone changes it. If something in your repository opens upgrade pull requests, such as Renovate, you can merge one. Or you can press **Update** in the flux-retro dashboard, which shows you the exact lines before it commits them.

Those two are becoming one. As of [flux-retro 0.3.3](https://github.com/kingdonb/flux-retro/releases/tag/v0.3.3), released this same evening, a dashboard release that matches an open proposal [also merges it](https://github.com/kingdonb/flux-retro/blob/main/docs/accepting-proposals.md). We have seen it work once: on December 24 at 02:36:14 UTC, a dashboard release of podinfo 7.1.0, on a test workload, merged [this pull request](https://github.com/urmanac/chudmax-mcp/pull/102), and GitHub showed it as merged two seconds later. We had opened that pull request by hand for the test.

## What else is worth telling it?

Nothing in the second half of this is really about versions. Something happened, a small script worked out the facts, and an agent said it in a sentence where a person would see it.

Mecris has things to say too, and its WhatsApp messages are off at the moment. Perhaps it could tell Hermes. That is only an idea; nothing is built. But once an agent can be told things, new versions are only the first thing worth telling it.
