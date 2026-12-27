{{- define "ai-industry-saas.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "ai-industry-saas.fullname" -}}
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
{{- end -}}

{{- define "ai-industry-saas.selectorLabels" -}}
app.kubernetes.io/name: {{ include "ai-industry-saas.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/component: api
{{- end -}}

{{- define "ai-industry-saas.labels" -}}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{ include "ai-industry-saas.selectorLabels" . }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/part-of: ai-industry-saas
{{- end -}}

{{- define "ai-industry-saas.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "ai-industry-saas.fullname" .) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{- define "ai-industry-saas.secretName" -}}
{{- default (printf "%s-secrets" (include "ai-industry-saas.fullname" .)) .Values.secret.existingSecret -}}
{{- end -}}

{{- define "ai-industry-saas.configMapName" -}}
{{- printf "%s-config" (include "ai-industry-saas.fullname" .) -}}
{{- end -}}

{{- define "ai-industry-saas.pvcName" -}}
{{- default (printf "%s-data" (include "ai-industry-saas.fullname" .)) .Values.persistence.existingClaim -}}
{{- end -}}

{{- define "ai-industry-saas.image" -}}
{{- if .Values.image.digest -}}
{{- printf "%s@%s" .Values.image.repository .Values.image.digest -}}
{{- else -}}
{{- printf "%s:%s" .Values.image.repository .Values.image.tag -}}
{{- end -}}
{{- end -}}
