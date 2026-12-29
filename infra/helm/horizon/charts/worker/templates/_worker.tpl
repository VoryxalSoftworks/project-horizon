{{- /* One worker process: python -m horizon.entrypoints.worker --task-queue <queue>. The same for a container of the
shared pod and for a worker of its own. Takes root, queue, container, envFrom, resources, poolSize, poolOverflow. */ -}}
{{- define "horizon.worker.container" -}}
- name: {{ .container }}
  image: {{ include "horizon.role.image" .root }}
  imagePullPolicy: {{ .root.Values.image.pullPolicy }}
  args:
    - "--task-queue"
    - {{ .queue | quote }}
  env:
    - name: HORIZON_ENVIRONMENT
      value: {{ include "horizon.role.environment" .root | quote }}
    - name: HORIZON_WORKER_SHUTDOWN_SECONDS
      value: {{ int .root.Values.shutdownSeconds | quote }}
    {{- with .root.Values.tenantKeyPattern }}
    - name: HORIZON_TENANT_KEY_PATTERN
      value: {{ . | quote }}
    {{- end }}
    {{- with .poolSize }}
    - name: HORIZON_PG_POOL_SIZE
      value: {{ int . | quote }}
    {{- end }}
    {{- with .poolOverflow }}
    - name: HORIZON_PG_POOL_MAX_OVERFLOW
      value: {{ int . | quote }}
    {{- end }}
  {{- with .envFrom }}
  envFrom: {{- toYaml . | nindent 4 }}
  {{- end }}
  # Ready once it has used the grant key, reached Temporal and run a query as its database role (ready_file of
  # horizon.entrypoints.worker), so a deploy whose Secret is wrong in one of these rolls back. The compute queue's worker
  # also waits for the pretrained models' weights in the lake (docs/04-operations/workers.md §4). No liveness probe: a
  # restart cures none of them, and the alert WorkerQueueUnserved covers a process that is stuck.
  readinessProbe:
    exec: { command: ["test", "-f", {{ printf "/tmp/horizon-worker-ready-%s" .queue | quote }}] }
    periodSeconds: 5
  resources: {{- toYaml .resources | nindent 4 }}
  securityContext: {{- toYaml .root.Values.securityContext | nindent 4 }}
  volumeMounts:
    - { name: tmp, mountPath: /tmp }
{{- end -}}
{{- define "horizon.worker.dedicatedSelector" -}}
app.kubernetes.io/name: horizon-worker-{{ .name }}
app.kubernetes.io/instance: {{ .root.Release.Name }}
{{- end -}}
{{- define "horizon.worker.dedicatedLabels" -}}
{{ include "horizon.worker.dedicatedSelector" . }}
app.kubernetes.io/part-of: horizon
app.kubernetes.io/component: worker
app.kubernetes.io/version: {{ .root.Values.image.tag | default .root.Chart.AppVersion | quote }}
horizon.dev/environment: {{ include "horizon.role.environment" .root }}
{{- end -}}
