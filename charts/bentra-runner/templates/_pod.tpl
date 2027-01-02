{{/*
Runner pod spec, shared by the Deployment and the KEDA ScaledJob. Two containers:
the claimer holds the pool token, claims jobs and heartbeats them; the executor
runs the steps under another uid with no pool token, and its PID-1 supervisor kills every
leftover process and wipes workspace, tmp and home after each job (runners/handoff.py).
Call with (dict "root" $ "once" bool).
*/}}
{{- define "bentra-runner.podSpec" -}}
{{- $root := .root -}}
{{- $v := $root.Values -}}
{{- $once := .once -}}
{{- /* Defaults here too: `helm upgrade --reuse-values` keeps the values of the chart
it upgrades from, without keys added since. */ -}}
{{- $claimer := $v.claimer | default dict -}}
{{- $claimerUid := $claimer.uid | default 1000 -}}
{{- $executorUid := ($v.executor | default dict).uid | default 1001 -}}
{{- $cache := $v.cache | default dict -}}
{{- $cacheUid := $cache.uid | default 1002 -}}
{{- $iac := $v.infrastructure | default dict -}}
{{- $iacMirror := $iac.mirror | default dict -}}
{{- $planKey := $iac.planKeySecret | default dict -}}
{{- /* The keeper never exits, so a one-job pod (which must complete) has none. */ -}}
{{- $sealed := and (not $once) (ne (toString ($cache.enabled | default true)) "false") -}}
{{- $cacheResources := $cache.resources | default (dict "requests" (dict "memory" "32Mi" "cpu" "20m") "limits" (dict "memory" "256Mi" "cpu" "500m")) -}}
{{- $claimerResources := $claimer.resources | default (dict "requests" (dict "memory" "64Mi" "cpu" "50m") "limits" (dict "memory" "256Mi" "cpu" "250m")) -}}
serviceAccountName: {{ include "bentra-runner.serviceAccountName" $root }}
terminationGracePeriodSeconds: {{ include "bentra-runner.terminationGracePeriodSeconds" $root }}
# Steps never need the Kubernetes API; a token here would be readable by them.
automountServiceAccountToken: false
{{- if $once }}
restartPolicy: Never
# A one-job pod whose other container died must not hold a slot forever.
activeDeadlineSeconds: {{ add (include "bentra-runner.longestJobSeconds" $root | int) 900 }}
{{- end }}
{{- with $v.imagePullSecrets }}
imagePullSecrets:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with $v.nodeSelector }}
nodeSelector:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with $v.tolerations }}
tolerations:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- with $v.affinity }}
affinity:
  {{- toYaml . | nindent 2 }}
{{- end }}
securityContext:
  runAsNonRoot: true
  fsGroup: {{ $claimerUid }}
  seccompProfile:
    type: RuntimeDefault
containers:
  - name: claimer
    image: {{ include "bentra-runner.image" $root | quote }}
    imagePullPolicy: {{ $v.image.pullPolicy }}
    command: ["python3", "/app/worker.py", "--claimer"{{ if $once }}, "--once"{{ end }}]
    securityContext:
      runAsUser: {{ $claimerUid }}
      runAsGroup: {{ $claimerUid }}
      allowPrivilegeEscalation: false
      readOnlyRootFilesystem: true
      capabilities:
        drop: ["ALL"]
    resources:
      {{- toYaml $claimerResources | nindent 6 }}
    envFrom:
      - configMapRef:
          name: {{ include "bentra-runner.fullname" $root }}-config
      - secretRef:
          name: {{ include "bentra-runner.secretName" $root }}
    env:
      # The claimer never downloads a snapshot; point the cache at its own tmp.
      - name: BENTRA_SNAPSHOT_CACHE
        value: /tmp/snapshots
      {{- if $planKey.name }}
      # Encrypts saved plans of Stacks on a customer state backend. Only here: a step runs as
      # the executor's user. The claimer hands it over with a job that needs it.
      - name: RUNNER_PLAN_KEY
        valueFrom:
          secretKeyRef:
            name: {{ $planKey.name | quote }}
            key: {{ $planKey.key | default "RUNNER_PLAN_KEY" | quote }}
      {{- end }}
      {{- with $v.extraEnv }}
      {{- toYaml . | nindent 6 }}
      {{- end }}
    volumeMounts:
      - name: handoff
        mountPath: /handoff
      - name: executor-state
        mountPath: /executor-state
        readOnly: true
      - name: claimer-tmp
        mountPath: /tmp
    {{- if not $once }}
    ports:
      - name: health
        containerPort: 8080
        protocol: TCP
    livenessProbe:
      httpGet:
        path: /health
        port: 8080
      initialDelaySeconds: 30
      periodSeconds: 10
    readinessProbe:
      httpGet:
        path: /ready
        port: 8080
      initialDelaySeconds: 10
      periodSeconds: 5
    {{- end }}
  - name: executor
    image: {{ include "bentra-runner.image" $root | quote }}
    imagePullPolicy: {{ $v.image.pullPolicy }}
    command: ["python3", "/app/worker.py", "--executor"{{ if $once }}, "--once"{{ end }}]
    securityContext:
      runAsUser: {{ $executorUid }}
      runAsGroup: {{ $executorUid }}
      allowPrivilegeEscalation: false
      readOnlyRootFilesystem: true
      capabilities:
        drop: ["ALL"]
    resources:
      {{- toYaml $v.resources | nindent 6 }}
    # Never the secret: the executor has no pool token, only each job's attempt token.
    envFrom:
      - configMapRef:
          name: {{ include "bentra-runner.fullname" $root }}-config
    env:
      - name: HOME
        value: /home/runner
      - name: TMPDIR
        value: /tmp
      # Job directories (and a step's .venv or node_modules) go on the workspace volume.
      - name: BENTRA_WORKSPACE_DIR
        value: /workspace
      # An apply still running shortly before the pod is killed is interrupted in good order.
      - name: BENTRA_TERMINATION_GRACE_SECONDS
        value: {{ include "bentra-runner.terminationGracePeriodSeconds" $root | quote }}
      - name: BENTRA_CLAIMER_UID
        value: {{ $claimerUid | quote }}
      - name: BENTRA_SNAPSHOT_CACHE
        value: /cache/snapshots
      # OpenTofu / Terraform releases for infrastructure steps: signature and checksum are
      # checked again on every use.
      - name: BENTRA_IAC_CACHE
        value: /cache/iac
      {{- with $iacMirror.opentofu }}
      - name: RUNNER_IAC_MIRROR_OPENTOFU
        value: {{ . | quote }}
      {{- end }}
      {{- with $iacMirror.terraform }}
      - name: RUNNER_IAC_MIRROR_TERRAFORM
        value: {{ . | quote }}
      {{- end }}
      - name: BENTRA_CACHE_EPOCH
        value: {{ $cache.epoch | default "" | quote }}
      {{- if $sealed }}
      # Module environments kept across jobs: read-only here, written only by the cache
      # container (runners/sealing.py).
      - name: BENTRA_SEALED_CACHE
        value: /sealed
      - name: BENTRA_SEAL_CONTROL_DIR
        value: /seal-ctl
      - name: BENTRA_SEAL_REQUEST_DIR
        value: /seal
      {{- end }}
      # Terraform / OpenTofu versions install into the wiped home, never into the image. The
      # versions the image ships are linked in at the start of each job (image_tools.py).
      - name: TFENV_CONFIG_DIR
        value: /home/runner/.tfenv
      - name: TOFUENV_CONFIG_DIR
        value: /home/runner/.tofuenv
      {{- with $v.extraEnv }}
      {{- toYaml . | nindent 6 }}
      {{- end }}
    volumeMounts:
      - name: handoff
        mountPath: /handoff
        readOnly: true
      - name: executor-state
        mountPath: /executor-state
      - name: workspace
        mountPath: /workspace
      - name: tmp
        mountPath: /tmp
      - name: home
        mountPath: /home/runner
      - name: cache
        mountPath: /cache
      {{- if $sealed }}
      - name: sealed
        mountPath: /sealed
        readOnly: true
      - name: seal
        mountPath: /seal
      - name: seal-ctl
        mountPath: /seal-ctl
        readOnly: true
      {{- end }}
      # Shared memory gets its own emptyDir so the wipe after each job reaches it.
      - name: shm
        mountPath: /dev/shm
      {{- with $v.extraVolumeMounts }}
      {{- toYaml . | nindent 6 }}
      {{- end }}
  {{- if $sealed }}
  # The only writer of the sealed cache. No token, no workflow or module code: it copies an
  # environment the executor's supervisor built before the job started.
  - name: cache
    image: {{ include "bentra-runner.image" $root | quote }}
    imagePullPolicy: {{ $v.image.pullPolicy }}
    command: ["python3", "/app/worker.py", "--cache-keeper"]
    securityContext:
      runAsUser: {{ $cacheUid }}
      runAsGroup: {{ $cacheUid }}
      allowPrivilegeEscalation: false
      readOnlyRootFilesystem: true
      capabilities:
        drop: ["ALL"]
    resources:
      {{- toYaml $cacheResources | nindent 6 }}
    env:
      - name: LOG_LEVEL
        value: {{ $v.config.logLevel | quote }}
      - name: BENTRA_SEALED_CACHE
        value: /sealed
      - name: BENTRA_SEAL_REQUEST_DIR
        value: /seal
      - name: BENTRA_SEAL_CONTROL_DIR
        value: /seal-ctl
      - name: BENTRA_SEAL_SOURCE_DIR
        value: /workspace/modules/environments
      - name: BENTRA_SEALED_CACHE_BYTES
        value: {{ $cache.sealedBytes | default "6442450944" | quote }}
    volumeMounts:
      - name: sealed
        mountPath: /sealed
      - name: seal-ctl
        mountPath: /seal-ctl
      - name: seal
        mountPath: /seal
        readOnly: true
      - name: workspace
        mountPath: /workspace
        readOnly: true
  {{- end }}
volumes:
  - name: handoff
    emptyDir:
      sizeLimit: 16Mi
  - name: executor-state
    emptyDir:
      sizeLimit: 1Mi
  - name: claimer-tmp
    emptyDir:
      sizeLimit: 64Mi
  - name: workspace
    emptyDir:
      sizeLimit: {{ $v.workspace.size }}
  - name: tmp
    emptyDir:
      sizeLimit: {{ $v.workspace.tmpSize | default "2Gi" }}
  - name: home
    emptyDir:
      sizeLimit: {{ $v.workspace.homeSize | default "2Gi" }}
  - name: shm
    emptyDir:
      medium: Memory
      sizeLimit: 256Mi
  # Snapshot archives and engine releases: kept across jobs (re-hashed on every use, so a
  # step can't poison them).
  - name: cache
    {{- if $v.workspace.existingClaim }}
    persistentVolumeClaim:
      claimName: {{ $v.workspace.existingClaim }}
    {{- else }}
    emptyDir:
      sizeLimit: {{ $v.workspace.cacheSize | default "5Gi" }}
    {{- end }}
  {{- if $sealed }}
  - name: seal
    emptyDir:
      sizeLimit: 1Mi
  # The cache's locks: this pod's own, even when the cache volume is shared.
  - name: seal-ctl
    emptyDir:
      sizeLimit: 1Mi
  - name: sealed
    {{- if $cache.existingClaim }}
    persistentVolumeClaim:
      claimName: {{ $cache.existingClaim }}
    {{- else }}
    emptyDir:
      sizeLimit: {{ $cache.sealedSize | default "10Gi" }}
    {{- end }}
  {{- end }}
  {{- with $v.extraVolumes }}
  {{- toYaml . | nindent 2 }}
  {{- end }}
{{- end }}
