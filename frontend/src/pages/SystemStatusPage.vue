<!-- File: frontend/src/pages/SystemStatusPage.vue -->
<!-- Purpose: Render the Admin-only overview for backend health, metrics, and storage operations. -->
<template>
  <main class="system-status-page app-page" aria-labelledby="system-status-title">
    <WorkbenchPageHeader
      title-id="system-status-title"
      kicker="系统状态"
      title="系统状态"
      description="只读查看后端就绪检查、任务工作进程、存储、队列和默认资源状态。"
      section-class="page-heading app-page-header"
    >
      <template #actions>
        <el-tag :type="readiness.tagType" effect="plain">{{ readiness.label }}</el-tag>
        <el-button :icon="Refresh" :loading="loading" @click="loadStatus">刷新状态</el-button>
      </template>
    </WorkbenchPageHeader>

    <ApiErrorAlert class="app-page-shell" :error="error" />

    <WorkbenchMetricStrip
      v-loading="loading"
      label="系统状态概览"
      :items="overviewItems"
      section-class="overview-grid"
    />

    <section v-if="blockers.length || warnings.length" class="status-alerts app-alert-stack app-page-shell" aria-label="就绪检查阻断和告警">
      <el-alert v-if="blockers.length" type="error" title="就绪检查阻断" :closable="false" show-icon>
        <ul class="status-list">
          <li v-for="blocker in blockers" :key="blocker">{{ formatReadinessItem(blocker) }}</li>
        </ul>
      </el-alert>
      <el-alert v-if="warnings.length" type="warning" title="就绪检查告警" :closable="false" show-icon>
        <ul class="status-list">
          <li v-for="warning in warnings" :key="warning">{{ formatReadinessItem(warning) }}</li>
        </ul>
      </el-alert>
    </section>

    <section class="status-panels app-page-shell" aria-label="系统状态详情">
      <WorkbenchPanelCard
        title="后端"
        subtitle="后端运行态和元数据存储。"
        card-class="status-panel"
      >
        <el-descriptions :column="1" border size="small">
          <el-descriptions-item v-for="item in backendItems" :key="item.label" :label="item.label">
            <span class="mono">{{ item.value }}</span>
          </el-descriptions-item>
        </el-descriptions>
      </WorkbenchPanelCard>

      <WorkbenchPanelCard
        title="工作进程"
        subtitle="任务执行模式、阶段调度器和队列存储。"
        card-class="status-panel"
      >
        <el-descriptions :column="1" border size="small">
          <el-descriptions-item v-for="item in workerItems" :key="item.label" :label="item.label">
            <span class="mono">{{ item.value }}</span>
          </el-descriptions-item>
        </el-descriptions>
      </WorkbenchPanelCard>

      <WorkbenchPanelCard
        title="存储"
        subtitle="产物存储、本地可写性和剩余空间。"
        card-class="status-panel"
      >
        <template #actions>
          <div class="toolbar">
            <router-link to="/system-status/file-retention">文件管理与清理</router-link>
          </div>
        </template>
        <el-descriptions :column="1" border size="small">
          <el-descriptions-item v-for="item in storageItems" :key="item.label" :label="item.label">
            <span class="mono">{{ item.value }}</span>
          </el-descriptions-item>
        </el-descriptions>
      </WorkbenchPanelCard>

      <WorkbenchPanelCard
        title="启动恢复状态"
        subtitle="进程启动恢复模式、就绪态及扫描/重投/失败计数。"
        card-class="status-panel"
      >
        <template #actions>
          <el-tag :type="startupRecoveryTagType" size="small" effect="plain">
            {{ startupRecoveryStatusLabel }}
          </el-tag>
        </template>
        <el-descriptions :column="1" border size="small">
          <el-descriptions-item v-for="item in startupRecoveryItems" :key="item.label" :label="item.label">
            <span class="mono">{{ item.value }}</span>
          </el-descriptions-item>
        </el-descriptions>
      </WorkbenchPanelCard>
    </section>

    <section class="status-panels status-panels-wide app-page-shell" aria-label="任务和资源状态">
      <WorkbenchPanelCard
        title="任务与队列"
        subtitle="任务状态和阶段消息计数。"
        card-class="status-panel"
      >
        <template #actions>
          <div class="toolbar">
            <router-link to="/system-status/ops-dashboard">运维看板</router-link>
            <router-link :to="{ path: '/jobs', query: { status: 'failed', sort: 'updated_at_desc' } }">
              失败任务
            </router-link>
            <router-link :to="{ path: '/jobs', query: { status: 'running', sort: 'updated_at_desc' } }">
              运行中任务
            </router-link>
          </div>
        </template>
        <div class="metric-table app-key-value-list">
          <div v-for="item in jobMetricItems" :key="item.label" class="metric-row app-key-value-row">
            <span>{{ item.label }}</span>
            <strong>{{ item.value }}</strong>
          </div>
        </div>
        <el-divider />
        <div class="metric-table app-key-value-list">
          <div v-for="item in stageMetricItems" :key="item.label" class="metric-row app-key-value-row">
            <span>{{ item.label }}</span>
            <strong>{{ item.value }}</strong>
          </div>
        </div>
        <el-divider />
        <div class="metric-table app-key-value-list">
          <div v-for="item in callbackMetricItems" :key="item.label" class="metric-row app-key-value-row">
            <span>{{ item.label }}</span>
            <strong>{{ item.value }}</strong>
          </div>
        </div>
      </WorkbenchPanelCard>

      <WorkbenchPanelCard
        title="资源版本"
        subtitle="当前默认资源版本；未上报字段会明确标记。"
        card-class="status-panel"
      >
        <el-descriptions :column="1" border size="small">
          <el-descriptions-item v-for="item in resourceItems" :key="item.label" :label="item.label">
            <span class="mono">{{ item.value }}</span>
          </el-descriptions-item>
        </el-descriptions>
      </WorkbenchPanelCard>
    </section>
  </main>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from "vue";
import { Refresh } from "@element-plus/icons-vue";

import { healthApi } from "@/api/health";
import type { HealthMetricsResponse, HealthReadyResponse, StartupRecoverySummary } from "@/api/types";
import ApiErrorAlert from "@/components/ApiErrorAlert.vue";
import WorkbenchMetricStrip, { type WorkbenchMetricItem } from "@/components/WorkbenchMetricStrip.vue";
import WorkbenchPageHeader from "@/components/WorkbenchPageHeader.vue";
import WorkbenchPanelCard from "@/components/WorkbenchPanelCard.vue";
import { booleanText, commonValueText, healthLabelText, missingText, readinessCodeText } from "@/utils/displayText";
import { normalizeApiError, type ApiClientError } from "@/utils/errors";
import { formatBytes, formatDateTime, jobStatusText } from "@/utils/format";

type DetailItem = {
  label: string;
  value: string;
};

type MetricItem = {
  label: string;
  value: number | string;
};

type ReadinessView = {
  key: "ready" | "blocked" | "degraded" | "unknown";
  label: string;
  description: string;
  tagType: "success" | "warning" | "danger" | "info";
};

const ready = ref<HealthReadyResponse | null>(null);
const metrics = ref<HealthMetricsResponse | null>(null);
const loading = ref(false);
const error = ref<ApiClientError | null>(null);
const refreshedAt = ref<string | null>(null);

const checks = computed(() => ready.value?.dependency_checks ?? {});
const blockers = computed(() => stringListCheck("readiness_blockers"));
const warnings = computed(() => stringListCheck("readiness_warnings"));
const appName = computed(() => ready.value?.app_name || metrics.value?.app_name || missingText());
const deploymentInfo = computed(() => ready.value?.deployment || metrics.value?.deployment || null);
const deploymentId = computed(() => deploymentInfo.value?.deployment_id || missingText());
const deploymentVersion = computed(() => deploymentInfo.value?.version || missingText());
const deploymentRuntimeLabel = computed(() => {
  const info = deploymentInfo.value;
  if (!info) {
    return missingText();
  }
  return `${commonValueText(info.environment)} · ${commonValueText(info.public_deployment_mode)} · ${formatDateTime(info.started_at)}`;
});
const auditEventsTotal = computed(() => metrics.value?.audit_events.total ?? 0);

const readiness = computed<ReadinessView>(() => {
  const deploymentReady = booleanCheck("deployment_init_ready");
  const needsAttention = booleanCheck("stage_spool_needs_attention");

  if (!ready.value && !metrics.value) {
    return {
      key: "unknown",
      label: "未知",
      description: "尚未取得 health 响应。",
      tagType: "info",
    };
  }
  if (deploymentReady === false || blockers.value.length > 0) {
    return {
      key: "blocked",
      label: "已阻断",
      description: "存在阻断项，默认处理链路不满足最小运行条件。",
      tagType: "danger",
    };
  }
  if (warnings.value.length > 0 || needsAttention === true) {
    return {
      key: "degraded",
      label: "有告警",
      description: "核心 readiness 可用，但存在需要关注的非阻断警告。",
      tagType: "warning",
    };
  }
  if (deploymentReady === true) {
    return {
      key: "ready",
      label: "就绪",
      description: "后端报告已满足最小运行条件。",
      tagType: "success",
    };
  }
  return {
    key: "unknown",
    label: "未知",
    description: "health 响应缺少 deployment readiness 结论。",
    tagType: "info",
  };
});
const overviewItems = computed<WorkbenchMetricItem[]>(() => [
  {
    id: "readiness",
    label: "整体状态",
    value: readiness.value.label,
    helper: readiness.value.description,
    statusKey: readiness.value.key,
  },
  {
    id: "app",
    label: "应用",
    value: appName.value,
    helper: `版本: ${deploymentVersion.value} · 就绪接口: ${endpointStatus(ready.value?.status)}`,
  },
  {
    id: "deployment",
    label: "部署",
    value: deploymentId.value,
    helper: deploymentRuntimeLabel.value,
  },
  {
    id: "metrics_at",
    label: "指标时间",
    value: formatDateTime(metrics.value?.generated_at),
    helper: `页面刷新：${formatDateTime(refreshedAt.value)}`,
  },
  {
    id: "audit_events",
    label: "审计事件",
    value: auditEventsTotal.value,
    helper: "来自 /api/v1/health/metrics · 查看日志",
  },
]);

const backendItems = computed<DetailItem[]>(() => [
  detailItem("app_name", appName.value),
  detailItem("app_version", deploymentInfo.value?.version),
  detailItem("deployment_id", deploymentInfo.value?.deployment_id),
  detailItem("app_env", deploymentInfo.value?.environment),
  detailItem("deployment_started_at", formatDateTime(deploymentInfo.value?.started_at)),
  detailItem("jobs_dir", ready.value?.jobs_dir),
  detailItem("metadata_store", metrics.value?.metadata_store || checkValue("effective_repository_backend")),
  detailItem("configured_repository", checkValue("configured_repository_backend")),
  detailItem("public_deployment_mode", checkValue("public_deployment_mode")),
]);

const workerItems = computed<DetailItem[]>(() => [
  detailItem("worker_mode", metrics.value?.worker_mode || checkValue("worker_mode")),
  detailItem("document_jobs_worker_backend", checkValue("document_jobs_worker_backend")),
  detailItem("document_jobs_celery_queue", checkValue("document_jobs_celery_queue")),
  detailItem("document_jobs_auto_execution", booleanCheck("document_jobs_automatic_execution_enabled")),
  detailItem("p0_document_jobs_required", booleanCheck("p0_document_jobs_required")),
  detailItem("p0_document_jobs_ready", booleanCheck("p0_document_jobs_ready")),
  detailItem("stage_dispatcher", metrics.value?.stage_dispatcher || checkValue("stage_dispatcher")),
  detailItem("stage_message_store", checkValue("stage_message_store")),
  detailItem("stage_spool_available", booleanCheck("stage_spool_dir_exists")),
  detailItem("stage_spool_needs_attention", booleanCheck("stage_spool_needs_attention")),
  detailItem("stage_spool_observation", checkValue("stage_spool_observation_status")),
]);

const storageItems = computed<DetailItem[]>(() => [
  detailItem("artifact_storage", metrics.value?.artifact_storage || checkValue("artifact_storage")),
  detailItem("jobs_dir_writable", booleanCheck("jobs_dir_writable")),
  detailItem("artifact_root_writable", booleanCheck("artifact_root_writable")),
  detailItem("artifact_disk_free", formatOptionalBytes(numberCheck("artifact_disk_free_bytes"))),
  detailItem("tmp_dir_exists", booleanCheck("tmp_dir_exists")),
]);

const startupRecoverySummary = computed<StartupRecoverySummary | null>(() => {
  const raw = checkValue("startup_recovery");
  if (!raw || typeof raw !== "object") {
    return null;
  }
  return raw as StartupRecoverySummary;
});

const startupRecoveryStatusLabel = computed(() => {
  const status = String(checkValue("startup_recovery_status") || startupRecoverySummary.value?.status || "not_started");
  const map: Record<string, string> = {
    not_started: "未开始",
    running: "恢复中",
    succeeded: "已完成",
    degraded: "部分降级",
    failed: "恢复失败",
    skipped: "已跳过",
  };
  return map[status] || status;
});

const startupRecoveryTagType = computed<"success" | "warning" | "danger" | "info">(() => {
  const status = String(checkValue("startup_recovery_status") || startupRecoverySummary.value?.status || "not_started");
  if (status === "succeeded") return "success";
  if (status === "failed") return "danger";
  if (status === "degraded" || status === "running") return "warning";
  return "info";
});

const startupRecoveryItems = computed<DetailItem[]>(() => {
  const summary = startupRecoverySummary.value;
  return [
    detailItem("startup_recovery_mode", checkValue("startup_recovery_mode") || summary?.mode),
    detailItem("startup_recovery_status", startupRecoveryStatusLabel.value),
    detailItem("startup_recovery_ready", booleanCheck("startup_recovery_ready") ?? summary?.ready),
    detailItem("startup_recovery_gate_ready", booleanCheck("startup_recovery_gate_ready")),
    detailItem("startup_recovery_scanned_jobs", summary?.scanned_jobs ?? 0),
    detailItem("startup_recovery_queued_jobs", summary?.queued_jobs ?? 0),
    detailItem("startup_recovery_ignored_callbacks", summary?.ignored_callback_messages ?? 0),
    detailItem("startup_recovery_failed_jobs", summary?.failed_jobs ?? 0),
    detailItem("startup_recovery_duration_ms", summary?.duration_ms != null ? `${summary.duration_ms} ms` : missingText()),
    detailItem("startup_recovery_note", summary?.error_code || summary?.skipped_reason || missingText()),
  ];
});

const jobMetricItems = computed<MetricItem[]>(() => [
  { label: jobStatusText.pending, value: jobCount("pending") },
  { label: jobStatusText.queued, value: jobCount("queued") },
  { label: jobStatusText.running, value: jobCount("running") },
  { label: jobStatusText.succeeded, value: jobCount("succeeded") },
  { label: jobStatusText.failed, value: jobCount("failed") },
  { label: jobStatusText.canceled, value: jobCount("canceled") },
]);

const stageMetricItems = computed<MetricItem[]>(() => [
  { label: healthLabelText("stage_pending"), value: stageCount("pending") },
  { label: healthLabelText("stage_running"), value: stageCount("running") },
  { label: healthLabelText("stage_failed"), value: stageCount("failed") },
  { label: healthLabelText("stale_running"), value: numberCheck("stage_spool_running_stale_messages") ?? 0 },
  { label: healthLabelText("stage_replayable"), value: numberCheck("stage_spool_replayable_messages") ?? 0 },
  { label: healthLabelText("stage_spool_oldest_running_age_seconds"), value: secondsLabel(numberCheck("stage_spool_oldest_running_age_seconds")) },
  { label: healthLabelText("document_jobs_stale"), value: numberCheck("document_jobs_running_stale_count") ?? 0 },
  { label: healthLabelText("document_jobs_timed_out"), value: numberCheck("document_jobs_timed_out_count") ?? 0 },
  { label: healthLabelText("document_jobs_oldest_age"), value: secondsLabel(numberCheck("document_jobs_running_oldest_age_seconds")) },
]);

const callbackMetricItems = computed<MetricItem[]>(() => [
  { label: healthLabelText("document_job_callback_pending_messages"), value: callbackCount("pending") },
  { label: healthLabelText("document_job_callback_running_messages"), value: callbackCount("running") },
  { label: healthLabelText("document_job_callback_failed_messages"), value: callbackCount("failed") },
  { label: healthLabelText("document_job_callback_ignored_messages"), value: callbackCount("ignored") },
  { label: healthLabelText("document_job_callback_replayable_messages"), value: numberCheck("document_job_callback_replayable_messages") ?? 0 },
  {
    label: healthLabelText("document_job_callback_oldest_replayable_age_seconds"),
    value: secondsLabel(numberCheck("document_job_callback_oldest_replayable_age_seconds")),
  },
]);

const resourceItems = computed<DetailItem[]>(() => [
  detailItem("default_template_version", resourceValue("default_template_version")),
  detailItem("default_term_rule_version", resourceValue("default_term_rule_version")),
  detailItem("default_translation_term_version", resourceValue("default_translation_term_version")),
  detailItem("default_translation_profile_version", resourceValue("default_translation_profile_version")),
  detailItem("template_versions", resourceValue("template_versions")),
  detailItem("term_rule_set_versions", resourceValue("term_rule_set_versions")),
  detailItem("translation_profile_versions", resourceValue("translation_profile_versions")),
]);

async function loadStatus(): Promise<void> {
  loading.value = true;
  error.value = null;
  try {
    const [readyResponse, metricsResponse] = await Promise.all([healthApi.getReady(), healthApi.getMetrics()]);
    ready.value = readyResponse;
    metrics.value = metricsResponse;
    refreshedAt.value = new Date().toISOString();
  } catch (caught) {
    error.value = normalizeApiError(caught);
  } finally {
    loading.value = false;
  }
}

function checkValue(key: string): unknown {
  return checks.value[key];
}

function stringListCheck(key: string): string[] {
  const value = checkValue(key);
  if (Array.isArray(value)) {
    return value.filter((item): item is string => typeof item === "string" && item.trim().length > 0);
  }
  if (typeof value === "string" && value.trim()) {
    return [value];
  }
  return [];
}

function booleanCheck(key: string): boolean | null {
  const value = checkValue(key);
  return typeof value === "boolean" ? value : null;
}

function numberCheck(key: string): number | null {
  const value = checkValue(key);
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function detailItem(key: string, value: unknown): DetailItem {
  return {
    label: healthLabelText(key),
    value: displayValue(value),
  };
}

function displayValue(value: unknown): string {
  if (value === null || value === undefined || value === "") {
    return missingText();
  }
  if (typeof value === "boolean") {
    return booleanText(value);
  }
  if (typeof value === "number") {
    return String(value);
  }
  if (typeof value === "string") {
    return commonValueText(value);
  }
  return JSON.stringify(value);
}

function formatOptionalBytes(value: number | null): string {
  if (value === null) {
    return missingText();
  }
  return formatBytes(value);
}

function secondsLabel(value: number | null): string {
  if (value === null) {
    return missingText();
  }
  return `${value} 秒`;
}

function jobCount(status: string): number {
  return metrics.value?.document_jobs?.[status] ?? metrics.value?.jobs[status] ?? 0;
}

function stageCount(status: string): number {
  return metrics.value?.stage_messages[status] ?? 0;
}

function callbackCount(status: string): number {
  return metrics.value?.document_job_callback_messages?.[status] ?? 0;
}

function resourceValue(key: string): string {
  const metricValue = metrics.value?.resources[key];
  if (metricValue !== undefined) {
    return displayValue(metricValue);
  }
  return displayValue(checkValue(key));
}

function endpointStatus(status: string | undefined): string {
  return displayValue(status);
}

function formatReadinessItem(code: string): string {
  return readinessCodeText(code);
}

onMounted(() => {
  void loadStatus();
});
</script>

<style scoped lang="scss">
.system-status-page {
  display: grid;
  gap: var(--app-space-4);
}

.page-heading {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--app-space-4);
  border-color: var(--app-color-primary-border);
}

.heading-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: var(--app-space-2);
}

.overview-grid {
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: var(--app-space-3);
}

.overview-card {
  border-color: var(--app-color-primary-border);
}

.metric-link {
  display: inline-block;
  margin-left: var(--app-space-2);
}

.readiness-card strong {
  font-size: 24px;
}

.readiness-card {
  min-height: 112px;
}

.status-list {
  margin: var(--app-space-2) 0 0;
  padding-left: 18px;
}

.status-panels {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--app-space-4);
}

.status-panel {
  border-color: var(--app-color-border);
}

.status-panel :deep(.el-descriptions__label) {
  color: var(--app-color-primary-rail);
  font-weight: 700;
}

.status-panels-wide {
  grid-template-columns: minmax(0, 1.2fr) minmax(0, 0.8fr);
}

@media (max-width: 920px) {
  .overview-grid,
  .status-panels,
  .status-panels-wide {
    grid-template-columns: repeat(2, minmax(0, 1fr));
  }
}

@media (max-width: 720px) {
  .page-heading {
    align-items: flex-start;
    flex-direction: column;
  }

  .heading-actions {
    align-items: flex-start;
    flex-direction: column;
  }

  .overview-grid,
  .status-panels,
  .status-panels-wide {
    grid-template-columns: 1fr;
  }
}
</style>
