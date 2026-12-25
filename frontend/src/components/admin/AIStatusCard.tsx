import { useTranslation } from 'react-i18next';
import { Link } from 'react-router';
import { Bot, ArrowRight } from 'lucide-react';
import { useAIStatus, useEmbeddingStats } from '@/hooks/use-admin';
import { usePermissions } from '@/hooks/use-permissions';
import { useAIStatusReader } from '@/hooks/use-ai-status-reader';
import { useSettingsAdmin } from '@/hooks/use-settings-admin';
import { semanticBadgeColors } from '@/lib/status-colors';
import {
  Card,
  CardContent,
  CardHeader,
  CardTitle,
} from '@/components/ui/card';
import { Badge } from '@/components/ui/badge';
import { formatNumber } from '@/lib/format';

const PERCENT = { style: 'percent', maximumFractionDigits: 2 } as const;

export function AIStatusCard() {
  const { t } = useTranslation('admin');
  const { can } = usePermissions();
  // /admin/ai-status is gated by require_ai_status_reader, which switches from
  // manage_users to manage_tenants in multi-tenant mode.
  const canReadAIStatus = useAIStatusReader();
  const canManageUsers = can('manage_users');
  // The settings link targets /admin/settings/ai, whose route gate
  // is mode-aware (manage_tenants in multi-tenant) — match it.
  const canAdminSettings = useSettingsAdmin();
  const { data: aiStatus, isLoading } = useAIStatus({ enabled: canReadAIStatus });
  // /admin/embedding-stats requires manage_users in BOTH tenancy
  // modes, so it keeps its own gate; the card gate alone would 403 for a
  // manage_tenants-only operator.
  const { data: embeddingStats } = useEmbeddingStats({
    enabled: canReadAIStatus && canManageUsers,
  });

  if (!canReadAIStatus || isLoading || !aiStatus) return null;

  return (
    <Card>
      <CardHeader>
        <CardTitle level={2} className="text-sm font-medium flex items-center gap-2">
          <Bot className="h-4 w-4" />
          {t('ai.cardTitle')}
        </CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        {!aiStatus.configured ? (
          <p className="text-sm text-muted-foreground">{t('ai.notConfigured')}</p>
        ) : (
          <>
            <div className="flex items-center justify-between text-sm">
              <span className="text-muted-foreground">{t('ai.provider')}</span>
              <span className="capitalize text-end break-all">{aiStatus.provider}</span>
            </div>
            <div className="flex items-center justify-between text-sm">
              <span className="text-muted-foreground">{t('ai.status')}</span>
              {aiStatus.enabled ? (
                <Badge variant="secondary" className={semanticBadgeColors.success}>
                  {t('ai.enabled')}
                </Badge>
              ) : (
                <Badge variant="secondary" className="border-border bg-muted text-muted-foreground">
                  {t('ai.disabled')}
                </Badge>
              )}
            </div>
            <div className="flex items-center justify-between text-sm">
              <span className="text-muted-foreground">{t('ai.semanticSearch')}</span>
              {aiStatus.semantic_search_enabled ? (
                <Badge variant="secondary" className={semanticBadgeColors.success}>
                  {t('ai.enabled')}
                </Badge>
              ) : (
                <Badge variant="secondary" className="border-border bg-muted text-muted-foreground">
                  {t('ai.disabled')}
                </Badge>
              )}
            </div>

            {/* Embedding coverage read-only */}
            {embeddingStats && (
              <div className="border-t pt-3 space-y-2">
                <div className="flex items-center justify-between text-sm">
                  <span className="text-muted-foreground">{t('ai.embeddingCoverage')}</span>
                  <span className="text-muted-foreground tabular-nums">
                    {formatNumber(embeddingStats.coverage_percent / 100, PERCENT)}
                  </span>
                </div>
                <div className="h-1.5 rounded-full bg-muted overflow-hidden">
                  <div
                    className="h-full rounded-full bg-primary transition-[width] duration-300 ease-out"
                    style={{ width: `${embeddingStats.coverage_percent}%` }}
                  />
                </div>
              </div>
            )}

            {/* Link to settings */}
            {canAdminSettings && (
              <div className="border-t pt-3">
                <Link
                  to="/admin/settings/ai"
                  className="inline-flex items-center gap-1.5 text-sm text-primary hover:underline"
                >
                  {t('ai.manageSettings')}
                  <ArrowRight className="h-3.5 w-3.5 rtl-mirror" />
                </Link>
              </div>
            )}
          </>
        )}
      </CardContent>
    </Card>
  );
}
