export type Provider = "telegram" | "whatsapp";

export type InboxMode = "unified" | "all";
export type SearchMode = "crm" | "telegram";
export type ChipKey =
  | "waiting"
  | "our_turn"
  | "unread"
  | "muted"
  | "hot_sla"
  | "ghosting_rescue";
export type VladQueueKey = "all" | "waiting_videos" | "videos_silent_24h" | "whales" | "unread";
export type InboxViewState = "loading" | "empty" | "none" | "filled" | "error";
export type ThreadViewState = "empty" | "loading" | "filled";
export type ThemeMode = "dark" | "light";
export type AiDraftMode = "draft" | "the_go" | "price_deflect" | "calm_bump";
export type DialogSlaLevel = "none" | "warn_5m" | "breach_15m";

export interface AccountItem {
  id: number;
  phone?: string | null;
  status?: string | null;
  health?: string | null;
  health_status?: string | null;
  provider?: string | null;
  sim_geo?: string | null;
  telegram_username?: string | null;
  username?: string | null;
  telegram_name?: string | null;
  daily_limit?: number | null;
  sent_today?: number | null;
  remaining_today?: number | null;
  proxy_mode?: string | null;
  connection_label?: string | null;
  is_demo?: boolean;
}

export interface StageItem {
  key: string;
  label: string;
  color?: string | null;
  position?: number;
}

export interface LeadsBootTotals {
  total_leads: number;
  pipeline_value: number;
  won_value: number;
  lost_value: number;
  total_pool_money: number;
  active_leads_count: number;
  won_leads_count: number;
}

export interface LeadsBootChipCounts {
  all: number;
  waiting_videos: number;
  videos_silent_24h: number;
  calls: number;
  whales?: number;
}

export interface LeadsBootMeta {
  total: number;
  truncated: boolean;
  per_stage: number;
  stage_counts: Record<string, number>;
  stage_sums: Record<string, number>;
  totals: LeadsBootTotals;
  chip_counts: LeadsBootChipCounts;
}

export interface LeadsBootResponse extends LeadsBootMeta {
  items: LeadItem[];
}

export interface LeadProperty {
  id?: number;
  name?: string;
  key?: string;
  type?: string;
  value_text?: string | null;
  value_int?: number | null;
}

export interface LeadEventItem {
  id: number;
  lead_id?: number;
  event_type: string;
  title?: string;
  created_at?: string;
  payload?: Record<string, unknown>;
}

export interface LeadNoteItem {
  id: number;
  body: string;
  created_at?: string;
}

export interface LeadItem {
  id: number;
  account_id?: number | null;
  account_phone?: string | null;
  account_name?: string | null;
  account_username?: string | null;
  sent_account_id?: number | null;
  sent_account_username?: string | null;
  dialog_id?: number | null;
  telegram_user_id?: number | null;
  username?: string | null;
  name?: string | null;
  phone?: string | null;
  provider?: string | null;
  company?: string | null;
  role?: string | null;
  niche?: string | null;
  status: string;
  amount?: number | null;
  currency?: string | null;
  monthly_value?: number | null;
  note?: string | null;
  next_step?: string | null;
  next_follow_up?: string | null;
  last_contacted?: string | null;
  folder_id?: number | null;
  folder_name?: string | null;
  airtable_status?: string | null;
  airtable_url?: string | null;
  lead_source?: string | null;
  scraper_source?: string | null;
  campaign_name?: string | null;
  step1_hook?: string | null;
  offer_type?: string | null;
  offer_details?: string | null;
  description?: string | null;
  email?: string | null;
  url?: string | null;
  website?: string | null;
  instagram_url?: string | null;
  telegram_channel?: string | null;
  video_status?: "none" | "waiting_videos" | "videos_sent" | "videos_silent_24h" | string | null;
  videos_sent_at?: string | null;
  who_is_summary?: string | null;
  who_is?: string | null;
  snooze_until?: string | null;
  snooze_cancel_on_reply?: boolean | number | null;
  call_at?: string | null;
  call_link?: string | null;
  read_status?: "replied" | "read" | "unread" | "not_sent";
  last_message_is_read?: boolean | null;
  read_at?: string | null;
  read_outbox_max_id?: number;
  properties?: LeadProperty[];
  notes?: LeadNoteItem[];
  events?: LeadEventItem[];
}

export interface PeerDialogSummary {
  dialog_id: number;
  account_id: number;
  account_username?: string | null;
  account_name?: string | null;
  account_health?: string | null;
  last_message_at?: string | null;
  last_from_peer?: number;
  unread_count?: number;
  is_waiting_our_answer?: boolean;
  read_outbox_max_id?: number;
  last_message_is_read?: boolean;
}

export interface DialogItem {
  id: number;
  dialog_id?: number;
  primary_dialog_id?: number;
  account_id: number;
  account_phone?: string | null;
  account_name?: string | null;
  account_username?: string | null;
  account_health?: string | null;
  telegram_user_id?: number | null;
  peer_id?: number | null;
  peer_type?: string | null;
  username?: string | null;
  name?: string | null;
  title?: string | null;
  phone?: string | null;
  company?: string | null;
  provider?: string | null;
  unread_count?: number | null;
  muted?: number | boolean | null;
  is_pinned_chat?: boolean | number | null;
  archived?: boolean | number | null;
  folder_id?: number | null;
  folder_name?: string | null;
  is_group?: number | boolean | null;
  is_bot?: number | boolean | null;
  is_online?: boolean | null;
  typing_status?: string | null;
  last_message_at?: string | null;
  last_message_preview?: string | null;
  last_from_peer?: number | null;
  last_message_direction?: "in" | "out" | string | null;
  read_outbox_max_id?: number;
  last_message_is_read?: boolean;
  waiting_our_answer?: boolean | null;
  is_waiting_our_answer?: boolean | null;
  video_status?: string | null;
  videos_sent_at?: string | null;
  snooze_until?: string | null;
  lead_id?: number | null;
  lead_status?: string | null;
  lead_amount?: number | null;
  lead_company?: string | null;
  lead_niche?: string | null;
  lead_airtable_status?: string | null;
  lead_airtable_url?: string | null;
  avatar_url?: string | null;
  avatar_cached?: boolean;
  avatar_missing?: boolean;
  peer_dialogs?: PeerDialogSummary[];
  ai_intent?: string | null;
  ai_intent_confidence?: number | null;
  sla_level?: DialogSlaLevel | string | null;
  sla_wait_minutes?: number | null;
  is_ghosting_rescue?: boolean | null;
}

export interface InboxCounts {
  waiting: number;
  our_turn: number;
  unread: number;
  muted: number;
  waiting_active?: number;
  waiting_videos?: number;
  videos_silent_24h?: number;
  whales?: number;
  hot_sla?: number;
  ghosting_rescue?: number;
}

export interface InboxResponsePayload {
  dialogs: DialogItem[];
  counts?: InboxCounts | null;
  queue_counts?: Record<string, number> | null;
  all_counts?: InboxCounts | null;
  raw_counts?: InboxCounts | null;
  workspace_total_dialogs?: number | null;
  total_dialogs?: number | null;
  grouped_total_leads?: number | null;
  q_applied?: boolean;
  search_applied?: boolean;
}

export interface MessageReaction {
  emoji: string;
  count: number;
  me: boolean;
  actors?: string[];
}

export interface MessageItem {
  id: number;
  dialog_id: number;
  account_id?: number | null;
  account_username?: string | null;
  account_name?: string | null;
  telegram_message_id?: number | null;
  direction: "in" | "out" | "note" | string;
  text?: string | null;
  formatted_html?: string | null;
  sent_at?: string | null;
  edited_at?: string | null;
  read_at?: string | null;
  is_read?: boolean;
  scheduled_at?: string | null;
  schedule_date?: string | null;
  reply_to_telegram_message_id?: number | null;
  forwarded_from?: string | null;
  is_pinned?: boolean | number | null;
  deleted_at?: string | null;
  deleted_by?: string | null;
  transcript_text?: string | null;
  transcript_status?: "ready" | "pending" | "unavailable" | "error" | string | null;
  transcript_engine?: string | null;
  reactions?: MessageReaction[] | null;
  reactions_json?: string | null;
  media_url?: string | null;
  media_type?: string | null;
  media_mime?: string | null;
  media_filename?: string | null;
  media_duration?: number | null;
  media_meta?: {
    duration?: number;
    waveform?: number[];
    filename?: string;
    file_name?: string;
    mime_type?: string;
    width?: number;
    height?: number;
    album_id?: string;
    [key: string]: unknown;
  } | null;
  is_snapshot_preview?: boolean;
  clientTempId?: string;
  localStatus?: "sending" | "failed";
  localError?: string;
}

export interface SnippetItem {
  id: number;
  shortcut: string;
  title: string;
  body: string;
  attachments_json?: string | null;
  macro_actions_json?: string | null;
  created_at?: string;
}

export interface InternalNoteItem {
  id: number;
  dialog_id: number;
  lead_id?: number | null;
  author_user: string;
  author_avatar?: string | null;
  body: string;
  mentions?: string[];
  mentions_json?: string | null;
  created_at: string;
}

export interface NotificationItem {
  id: number;
  user_target?: string;
  kind: string;
  dialog_id?: number | null;
  lead_id?: number | null;
  title: string;
  body?: string | null;
  read_at?: string | null;
  tg_sent_at?: string | null;
  created_at: string;
}

export interface PresenceItem {
  dialog_id: number;
  user_name: string;
  action?: string;
  updated_at: string;
}

export interface CalendarEventItem {
  id?: number;
  uid: string;
  item_kind: string;
  title: string;
  event_type: string;
  start_at: string;
  end_at?: string | null;
  date?: string;
  all_day?: boolean;
  lead_id?: number | null;
  lead_name?: string | null;
  lead_username?: string | null;
  lead_company?: string | null;
  lead_status?: string | null;
  meet_link?: string | null;
  notes?: string | null;
  status?: string;
  source?: string;
  color?: string;
}

export interface TodayFocusData {
  date?: string;
  calls?: CalendarEventItem[];
  silent_24h?: DialogItem[];
  waiting_videos?: DialogItem[];
  stats?: Record<string, number>;
  [key: string]: unknown;
}

export interface FolderItem {
  id: number;
  account_id: number;
  telegram_folder_id: number;
  title: string;
  sync_enabled?: boolean | number;
  leads_count?: number;
}

export interface ClientProfileData {
  primary_dialog_id?: number | null;
  lead?: LeadItem | null;
  telegram_profile?: {
    full_name?: string | null;
    username?: string | null;
    phone?: string | null;
    peer_id?: number | null;
    provider?: string | null;
    bio?: string | null;
    status_text?: string | null;
    avatar_url?: string | null;
    tg_url?: string | null;
    source?: string | null;
    fetched_at?: string | null;
    is_premium?: boolean;
    is_verified?: boolean;
    is_scam?: boolean;
    is_fake?: boolean;
    personal_channel?: string | null;
    common_chats_count?: number | null;
  } | null;
  dialogs?: Array<Record<string, unknown>>;
  outreach?: Array<{
    campaign_id?: number;
    campaign_name?: string;
    status?: string;
    sent_account_username?: string | null;
    sent_account_name?: string | null;
    assigned_account_username?: string | null;
    assigned_account_name?: string | null;
    current_step?: number;
    last_sent_at?: string;
    hook?: string;
    their_angle?: string;
    our_angle?: string;
    extra?: Record<string, string>;
  }>;
  recent_messages?: Array<Record<string, unknown>>;
  reminders?: Array<{ id: number; due_at?: string; text: string; done_at?: string | null }>;
  stats?: {
    total_messages?: number;
    in_messages?: number;
    out_messages?: number;
    total_dialogs?: number;
    campaigns_count?: number;
    last_contact_at?: string | null;
  };
}

export interface AiReplyDraftResponse {
  ok?: boolean;
  draft?: string;
  text?: string;
  mode?: AiDraftMode | string;
  intent?: string | null;
  used_llm?: boolean;
  model?: string | null;
  warnings?: string[];
}

export interface SendAndSnoozeResponse {
  ok?: boolean;
  message?: MessageItem | null;
  snooze_until?: string | null;
  snooze_hours?: number;
  snooze_cancel_on_reply?: boolean | number;
  [key: string]: unknown;
}

export interface AccountHealthRow {
  id?: number;
  account_id?: number;
  phone?: string | null;
  name?: string | null;
  username?: string | null;
  telegram_username?: string | null;
  telegram_name?: string | null;
  sim_geo?: string | null;
  status?: string | null;
  health?: string | null;
  health_status?: string | null;
  sent_7d?: number;
  read_7d?: number;
  read_rate_pct?: number;
  reply_7d?: number;
  positive_reply_7d?: number;
  positive_reply_rate_pct?: number;
  spambot_hits?: number;
  peer_flood_hits?: number;
  unread_drop_flagged?: boolean;
  cooldown_until?: string | null;
  pending_count?: number;
}

export interface AccountHealthMatrixResponse {
  ok?: boolean;
  accounts?: AccountHealthRow[];
  rows?: AccountHealthRow[];
  items?: AccountHealthRow[];
  days?: number;
  pool_median_read_rate_pct?: number | null;
  auto_paused_ids?: number[];
}

export interface AccountFailoverResponse {
  ok?: boolean;
  dead_account_id?: number;
  reassigned?: number;
  reassigned_count?: number;
  skipped?: number;
  target_accounts?: number[];
  reason?: string;
  [key: string]: unknown;
}

export interface StratifiedAbVariantStats {
  variant?: string;
  variant_key?: string;
  label?: string;
  sent?: number;
  read?: number;
  raw_replies?: number;
  positive_replies?: number;
  positive_reply_rate_pct?: number;
  read_to_positive_pct?: number;
}

export interface StratifiedAbReport {
  variants?: Record<string, StratifiedAbVariantStats> | StratifiedAbVariantStats[];
  z_score?: number | null;
  p_value?: number | null;
  winner_status?: string | null;
  balanced?: boolean | null;
  min_read_per_variant?: number;
}

export interface Rp100SourceRow {
  lead_source?: string;
  source?: string;
  contacted?: number;
  read?: number;
  positive_replies?: number;
  calls_booked?: number;
  won_count?: number;
  won_revenue_usd?: number;
  rp100_usd?: number;
  junk_rate_pct?: number;
  recommended_quota_weight?: number;
}

export interface AbRp100AnalyticsResponse {
  ok?: boolean;
  ab?: StratifiedAbReport | null;
  stratified_ab?: StratifiedAbReport | null;
  ab_report?: StratifiedAbReport | null;
  variants?: Record<string, StratifiedAbVariantStats> | StratifiedAbVariantStats[];
  winner_status?: string | null;
  p_value?: number | null;
  z_score?: number | null;
  rp100?: {
    sources?: Rp100SourceRow[] | Record<string, Rp100SourceRow>;
    rows?: Rp100SourceRow[];
    total_revenue_usd?: number;
    total_won_revenue_usd?: number;
    overall_rp100_usd?: number;
  } | null;
  source_roi?: {
    sources?: Rp100SourceRow[] | Record<string, Rp100SourceRow>;
    rows?: Rp100SourceRow[];
  } | null;
  sources?: Rp100SourceRow[] | Record<string, Rp100SourceRow>;
  source_weights?: Record<string, number>;
  days?: number;
}

export interface CrmBridge {
  openClientProfile?: (leadId: number | null, dialogId: number | null) => void;
  showToast?: (msg: string, kind?: "ok" | "error") => void;
  setWorkspaceDialogsTotal?: (n: number) => void;
  setWorkspaceLeads?: (items: LeadItem[], meta?: LeadsBootMeta | null) => void;
  setLiveStatus?: (ok: boolean) => void;
  onLeadUpdated?: (updatedLead: LeadItem) => void;
  switchSheet?: (sheetName: string) => void;
  openAccountsModal?: (opts?: {
    openAuth?: boolean;
    tab?: "phone" | "session" | "whatsapp";
    accountId?: number;
    reauth?: boolean;
  }) => void;
  getStagesPromise?: () => Promise<StageItem[]> | null;
  invalidateStages?: () => Promise<StageItem[]> | void;
  getBootData?: () => {
    accounts?: AccountItem[];
    leads?: LeadItem[];
    stages?: StageItem[];
    stagesLoaded?: boolean;
  };
}

export interface InboxV2Bridge {
  selectDialogById: (dialogId: number) => Promise<void>;
  prefillDraftForDialog?: (dialogId: number, text: string) => Promise<void>;
  openLeadDialog: (leadOrId: number | LeadItem) => Promise<void>;
  refresh: (opts?: { accountId?: string | number }) => Promise<void>;
  setAccounts: (accounts: AccountItem[]) => void;
  setLeads: (leads: LeadItem[]) => void;
  setStages: (stages: StageItem[]) => void;
  setQueue?: (queue: VladQueueKey) => void;
  setVladQueue?: (queue: VladQueueKey) => void;
  setFolderId?: (folderId: number | null) => void;
  toggleNotifications?: () => void;
  openNotifications?: () => void;
  openCommandPalette?: () => void;
  getState: () => {
    activeDialogId: number | null;
    mode: InboxMode;
    searchMode: SearchMode;
    sessionFilter: string;
    activeQueue?: VladQueueKey;
    counts: InboxCounts;
    dialogCount: number;
    liveOk: boolean;
  };
}

declare global {
  interface Window {
    __INBOX_V2_ACTIVE__?: boolean;
    __INBOX_V2_BRIDGE__?: InboxV2Bridge;
    __CRM_BRIDGE__?: CrmBridge;
    __PENDING_DEEP_LINK_DRAFT__?: { dialogId: number; text: string } | null;
    __lastCopiedSnippet?: string;
  }
}
