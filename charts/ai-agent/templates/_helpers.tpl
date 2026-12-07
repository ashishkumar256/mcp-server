{{- define "ai-agent.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end }}

{{- define "ai-agent.fullname" -}}
{{- if .Values.fullnameOverride -}}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- $name := default .Chart.Name .Values.nameOverride -}}
{{- if contains $name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}
{{- end }}

{{- define "ai-agent.credentialsSecretName" -}}
{{- printf "%s-credentials" (include "ai-agent.fullname" .) | trunc 63 | trimSuffix "-" -}}
{{- end }}

{{- define "ai-agent.secretName" -}}
{{- if .Values.credentials.groqApiKey -}}
{{- include "ai-agent.credentialsSecretName" . -}}
{{- else -}}
{{- required "Set credentials.groqApiKey or credentials.existingSecret" .Values.credentials.existingSecret -}}
{{- end -}}
{{- end }}

{{- define "ai-agent.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" }}
app.kubernetes.io/name: {{ include "ai-agent.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}
