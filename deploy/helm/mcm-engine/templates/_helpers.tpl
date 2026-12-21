{{/* Expand the name of the chart. */}}
{{- define "mcm-engine.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/* Fully qualified app name. */}}
{{- define "mcm-engine.fullname" -}}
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

{{- define "mcm-engine.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "mcm-engine.labels" -}}
helm.sh/chart: {{ include "mcm-engine.chart" . }}
{{ include "mcm-engine.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end -}}

{{- define "mcm-engine.selectorLabels" -}}
app.kubernetes.io/name: {{ include "mcm-engine.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "mcm-engine.serviceAccountName" -}}
{{- if .Values.serviceAccount.create -}}
{{- default (include "mcm-engine.fullname" .) .Values.serviceAccount.name -}}
{{- else -}}
{{- default "default" .Values.serviceAccount.name -}}
{{- end -}}
{{- end -}}

{{/* Name of the bundled Postgres workload/service. */}}
{{- define "mcm-engine.postgres.fullname" -}}
{{- printf "%s-postgres" (include "mcm-engine.fullname" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{/* Secret that holds the Postgres password + assembled DSN. */}}
{{- define "mcm-engine.dsnSecretName" -}}
{{- if and (not .Values.postgresql.enabled) .Values.externalDatabase.existingSecret -}}
{{- .Values.externalDatabase.existingSecret -}}
{{- else -}}
{{- include "mcm-engine.fullname" . -}}
{{- end -}}
{{- end -}}

{{/* Whether every replica can mount the identity volume at once. */}}
{{- define "mcm-engine.identity.shared" -}}
{{- $p := .Values.identity.persistence -}}
{{- if and $p.enabled $p.existingClaim -}}
{{- if $p.existingClaimShared }}yes{{ end -}}
{{- else if and $p.enabled (has "ReadWriteMany" $p.accessModes) -}}
yes
{{- end -}}
{{- end -}}

{{- define "mcm-engine.identity.claim" -}}
{{- default (printf "%s-identity" (include "mcm-engine.fullname" .)) .Values.identity.persistence.existingClaim -}}
{{- end -}}

{{- define "mcm-engine.identity.dir" -}}
{{- printf "%s/identity" (trimSuffix "/" .Values.identity.mountPath) -}}
{{- end -}}

{{/*
Fail fast on missing required config, then render nothing. Called from a template
that is always evaluated.
*/}}
{{/* The Service port of plain HTTP; empty when it stays inside the pod. */}}
{{- define "mcm-engine.plainPort" -}}
{{- if and .Values.service.port (not .Values.mcm.pairedOnly) -}}{{ .Values.service.port }}{{- end -}}
{{- end -}}

{{- define "mcm-engine.validate" -}}
{{- if .Values.postgresql.enabled -}}
{{- if not .Values.postgresql.auth.password -}}
{{- fail "postgresql.enabled is true but no password set: set postgresql.auth.password (or use an external database)" -}}
{{- end -}}
{{- else -}}
{{- if and (not .Values.externalDatabase.dsn) (not .Values.externalDatabase.existingSecret) -}}
{{- fail "postgresql.enabled is false but no external database given: set externalDatabase.dsn or externalDatabase.existingSecret" -}}
{{- end -}}
{{- end -}}
{{- if and .Values.mcm.tlsPort (gt (int .Values.replicaCount) 1) (not (include "mcm-engine.identity.shared" .)) -}}
{{- fail (printf "replicaCount is %d but the server's key is not on a volume every pod can mount, so each replica would make its own key and a paired client would find a different server from one connection to the next. Either keep replicaCount at 1, or set identity.persistence.accessModes={ReadWriteMany} with a storage class that supports it, or name such a claim in identity.persistence.existingClaim and set identity.persistence.existingClaimShared=true." (int .Values.replicaCount)) -}}
{{- end -}}
{{- if and .Values.ingress.enabled .Values.ingress.passthrough (not .Values.mcm.tlsPort) -}}
{{- fail "ingress.passthrough is true and mcm.tlsPort is 0: there is no encrypted port to pass connections through to." -}}
{{- end -}}
{{- if and .Values.ingress.enabled .Values.ingress.passthrough .Values.ingress.tls -}}
{{- fail "ingress.passthrough is true and ingress.tls is set: an Ingress that holds a certificate ends the encrypted connection itself and shows clients its own key, so the key every paired client holds for the server would not match and each of them would refuse to connect. Take ingress.tls out; the server's own key is the one clients check." -}}
{{- end -}}
{{- if and .Values.ingress.enabled (not .Values.ingress.passthrough) (not (include "mcm-engine.plainPort" .)) -}}
{{- fail "ingress.enabled is true, and plain HTTP is kept inside the server's pod (mcm.pairedOnly is true, or service.port is 0): an Ingress that forwards plain HTTP from another pod has nothing to reach. Either set service.port back to the plain port with mcm.pairedOnly false, or turn the Ingress off and give the Service an address (service.type LoadBalancer or NodePort), or set ingress.passthrough=true once your ingress controller is set to pass encrypted connections through untouched to port 8443: it must not end them itself, because clients check the server's own key." -}}
{{- end -}}
{{- if and (not (include "mcm-engine.plainPort" .)) (not .Values.mcm.tlsPort) -}}
{{- fail "no plain port is published (service.port is 0 or mcm.pairedOnly is true) and mcm.tlsPort is 0: the server would publish no port at all. Set one of them." -}}
{{- end -}}
{{- end -}}
