{{/*
Expand the name of the chart.
*/}}
{{- define "bentra-runner.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
*/}}
{{- define "bentra-runner.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart label.
*/}}
{{- define "bentra-runner.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels.
*/}}
{{- define "bentra-runner.labels" -}}
helm.sh/chart: {{ include "bentra-runner.chart" . }}
{{ include "bentra-runner.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels.
*/}}
{{- define "bentra-runner.selectorLabels" -}}
app.kubernetes.io/name: {{ include "bentra-runner.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Service account name.
*/}}
{{- define "bentra-runner.serviceAccountName" -}}
{{- if .Values.serviceAccount.name }}
{{- .Values.serviceAccount.name }}
{{- else }}
{{- include "bentra-runner.fullname" . }}
{{- end }}
{{- end }}

{{/*
The image every container runs: by digest when image.digest is set (the tag is then only a
label), else by tag.
*/}}
{{- define "bentra-runner.image" -}}
{{- $image := .Values.image -}}
{{- if $image.digest -}}
{{- printf "%s@%s" $image.repository $image.digest -}}
{{- else -}}
{{- printf "%s:%s" $image.repository $image.tag -}}
{{- end -}}
{{- end }}

{{/*
The Secret holding BENTRA_RUNNER_TOKEN: one you created (runner.existingSecret) or the
chart's own.
*/}}
{{- define "bentra-runner.secretName" -}}
{{- $runner := .Values.runner | default dict -}}
{{- if $runner.existingSecret -}}
{{- $runner.existingSecret -}}
{{- else -}}
{{- printf "%s-secrets" (include "bentra-runner.fullname" .) -}}
{{- end -}}
{{- end }}

{{/*
Seconds the longest job may need: config.executionTimeout, or the two hours Bentra gives a Stack's
run when that is more, + one step timeout + 5 minutes for setup and completion.
*/}}
{{- define "bentra-runner.longestJobSeconds" -}}
{{- add (max (int .Values.config.executionTimeout) 7200) (int .Values.config.stepTimeout) 300 -}}
{{- end }}

{{/*
Seconds a runner gets after SIGTERM: it stops claiming jobs and finishes the one in progress.
*/}}
{{- define "bentra-runner.terminationGracePeriodSeconds" -}}
{{- .Values.terminationGracePeriodSeconds | default (include "bentra-runner.longestJobSeconds" .) -}}
{{- end }}
