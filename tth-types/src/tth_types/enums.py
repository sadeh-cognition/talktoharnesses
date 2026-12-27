"""Wire-stable domain enumerations."""

from __future__ import annotations

from enum import StrEnum


class HarnessKind(StrEnum):
    GROK = "grok"
    CURSOR = "cursor"
    CODEX = "codex"
    CLAUDE = "claude"
    OPENCODE = "opencode"
    PRIME_AGENT = "prime_agent"
    MUSE = "muse"
    ANTIGRAVITY = "antigravity"
    HARNESS = "harness"


class ConversationStatus(StrEnum):
    IDLE = "idle"
    RUNNING = "running"
    WAITING = "waiting"
    BACKGROUND_ACTIVE = "background_active"
    ARCHIVED = "archived"


class TurnStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING = "waiting"
    COMPLETED = "completed"
    INTERRUPTED = "interrupted"
    FAILED = "failed"
    OUTCOME_UNKNOWN = "outcome_unknown"


TERMINAL_TURN_STATUSES = frozenset(
    {
        TurnStatus.COMPLETED,
        TurnStatus.INTERRUPTED,
        TurnStatus.FAILED,
        TurnStatus.OUTCOME_UNKNOWN,
    }
)
"""The statuses a turn ends in."""


class CommandStatus(StrEnum):
    ACCEPTED = "accepted"
    CLAIMED = "claimed"
    DELIVERY_STARTED = "delivery_started"
    DELIVERED = "delivered"
    SETTLED = "settled"
    COALESCED = "coalesced"
    OUTCOME_UNKNOWN = "outcome_unknown"


TERMINAL_COMMAND_STATUSES = frozenset(
    {
        CommandStatus.SETTLED,
        CommandStatus.COALESCED,
        CommandStatus.OUTCOME_UNKNOWN,
    }
)
"""The statuses a command ends in."""


class CommandKind(StrEnum):
    SUBMIT_TURN = "submit_turn"
    STEER = "steer"
    EDIT_QUEUED = "edit_queued"
    CANCEL_QUEUED = "cancel_queued"
    INTERRUPT = "interrupt"
    ANSWER_INTERACTION = "answer_interaction"
    SWITCH_HARNESS = "switch_harness"


class InteractionKind(StrEnum):
    APPROVAL = "approval"
    STRUCTURED_QUESTION = "structured_question"


class InteractionStatus(StrEnum):
    PENDING = "pending"
    DRAFT = "draft"
    SUBMITTED = "submitted"
    RESOLVED = "resolved"
    CANCELLED = "cancelled"


class ApprovalDecision(StrEnum):
    """Immediate provider answer for one interaction request."""

    ALLOW_ONCE = "allow_once"
    ALLOW_SESSION = "allow_session"
    DENY = "deny"
    CANCEL = "cancel"


class ApprovalRuleDecision(StrEnum):
    """Persistent rule outcome (distinct from immediate ApprovalDecision)."""

    ALLOW = "allow"
    DENY = "deny"


class ApprovalRuleScopeKind(StrEnum):
    CONVERSATION = "conversation"
    HARNESS_INSTANCE = "harness_instance"
    EXECUTABLE = "executable"
    SUBJECT = "subject"
    USER = "user"
    PRINCIPAL_GLOBAL = "principal_global"


class MessageRole(StrEnum):
    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"


class ActivityStatus(StrEnum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class ProcessStatus(StrEnum):
    STARTING = "starting"
    RUNNING = "running"
    EXITED = "exited"
    FAILED = "failed"
    TERMINATED = "terminated"
    ORPHANED = "orphaned"


class RecoveryTrigger(StrEnum):
    STARTUP = "startup"
    TAKEOVER = "takeover"
    SHUTDOWN = "shutdown"
    LEGACY = "legacy"


class RecoveryAction(StrEnum):
    NO_ACTION = "no_action"
    RECLAIM = "reclaim"
    OUTCOME_UNKNOWN = "outcome_unknown"
    NATIVE_RESUME = "native_resume"
    # Took over a split session that outlived the previous proxy process.
    REATTACH = "reattach"
    HANDOFF_FALLBACK = "handoff_fallback"
    INVARIANT_FAILURE = "invariant_failure"


class RecoveryResultCode(StrEnum):
    SUCCESS = "success"
    ABANDONED = "abandoned"
    FAILED = "failed"
    NO_ACTION = "no_action"
    LEGACY_UNKNOWN = "legacy_unknown"


class RecoveryReasonCode(StrEnum):
    WORKER_LOST = "worker_lost"
    DELIVERY_AMBIGUOUS = "delivery_ambiguous"
    # A native resume after a proxy restart cannot continue the turn that was
    # in flight: the old split session and its harness process ended with the
    # proxy's event stream.
    TURN_LOST_ON_RESTART = "turn_lost_on_restart"
    # The split session outlived the proxy; the turn continues where the
    # committed events left off.
    SESSION_REATTACHED = "session_reattached"
    RESUME_UNSUPPORTED = "resume_unsupported"
    RESUME_REJECTED = "resume_rejected"
    PROVIDER_INCOMPATIBLE = "provider_incompatible"
    EXECUTABLE_CHANGED = "executable_changed"
    UNCHANGED_LAUNCH = "unchanged_launch"
    RECOVERY_FALLBACK = "recovery_fallback"
    INVARIANT_FAILURE = "invariant_failure"
    LEGACY_UNKNOWN = "legacy_unknown"
    NO_ACTION = "no_action"


class ObservedDeliveryPhase(StrEnum):
    ACCEPTED = "accepted"
    CLAIMED = "claimed"
    DELIVERY_STARTED = "delivery_started"
    DELIVERED = "delivered"
    SETTLED = "settled"
    COALESCED = "coalesced"
    OUTCOME_UNKNOWN = "outcome_unknown"
    NONE = "none"


class FileOperation(StrEnum):
    READ = "read"
    CREATE = "create"
    MODIFY = "modify"
    DELETE = "delete"


class ToolOutcome(StrEnum):
    SUCCESS = "success"
    FAILURE = "failure"
    CANCELLED = "cancelled"
    UNKNOWN = "unknown"


class ErrorCode(StrEnum):
    SANDBOX_POLICY_REQUIRED = "sandbox_policy_required"
    SANDBOX_POLICY_DENIED = "sandbox_policy_denied"
    CREDENTIAL_PROXY_UNSUPPORTED = "credential_proxy_unsupported"
    PERSISTENCE_REQUIRED = "persistence_required"
    CONVERSATION_BUSY = "conversation_busy"
    MODE_CHANGE_WHILE_ACTIVE = "mode_change_while_active"
    UNSUPPORTED_NATIVE_EVENT = "unsupported_native_event"
    PROTOCOL_ERROR = "protocol_error"
    PROVIDER_INCOMPATIBLE = "provider_incompatible"
    WORKING_DIRECTORY_NOT_FOUND = "working_directory_not_found"
    WORKSPACE_ROOT_NOT_FOUND = "workspace_root_not_found"
    INVALID_EXECUTABLE = "invalid_executable"
    EXECUTABLE_OWNER_MISMATCH = "executable_owner_mismatch"
    RUNTIME_TIMEOUT = "runtime_timeout"
    RUNTIME_START_FAILED = "runtime_start_failed"
    INVALID_STATE = "invalid_state"
    INTERACTION_ALREADY_RESOLVED = "interaction_already_resolved"
    QUEUED_PROMPT_NOT_EDITABLE = "queued_prompt_not_editable"
    UNKNOWN_HARNESS_KIND = "unknown_harness_kind"
    DUPLICATE_REGISTRATION = "duplicate_registration"
    HARNESS_NOT_REGISTERED = "harness_not_registered"
    SANDBOX_PREPARING = "sandbox_preparing"
    SANDBOX_UNAVAILABLE = "sandbox_unavailable"
    SANDBOX_PATH_NOT_MOUNTED = "sandbox_path_not_mounted"
    WORKSPACE_SETUP_FAILED = "workspace_setup_failed"
    NO_ACTIVE_TURN = "no_active_turn"
    NO_QUEUED_PROMPT = "no_queued_prompt"
    IDEMPOTENCY_CONFLICT = "idempotency_conflict"
    HARNESS_IN_USE = "harness_in_use"
    OPTIMISTIC_CONFLICT = "optimistic_conflict"
    STALE_OWNER = "stale_owner"
    WORKER_LEASE_UNAVAILABLE = "worker_lease_unavailable"
    WORKER_UNAVAILABLE = "worker_unavailable"
    INVALID_CURSOR = "invalid_cursor"
    INVALID_SEARCH_QUERY = "invalid_search_query"
    NOT_FOUND = "not_found"
    PERMISSION_DENIED = "permission_denied"
    LOGIN_IN_PROGRESS = "login_in_progress"


class ExecutableReason(StrEnum):
    """Why a harness's CLI cannot be used: ``details["reason"]`` of an
    ``invalid_executable`` or ``executable_owner_mismatch``."""

    NOT_FOUND_ON_PATH = "not_found_on_path"
    NOT_FOUND = "not_found"
    CANNOT_REACH = "cannot_reach"
    NOT_A_FILE = "not_a_file"
    NOT_EXECUTABLE = "not_executable"
    OWNER_MISMATCH = "owner_mismatch"
    OWNERSHIP_UNREADABLE = "ownership_unreadable"
    PYWIN32_MISSING = "pywin32_missing"
    BATCH_FILE_UNSAFE_ARGS = "batch_file_unsafe_args"
    SPAWN_FAILED = "spawn_failed"


class DirectoryReason(StrEnum):
    """Why a harness cannot work in a directory that exists: ``details["reason"]`` of a
    ``working_directory_not_found`` or ``workspace_root_not_found``."""

    NOT_A_DIRECTORY = "not_a_directory"
    CANNOT_ENTER = "cannot_enter"


class IncompatibleReason(StrEnum):
    """What a ``provider_incompatible`` found: its ``details["reason"]``."""

    AUTHENTICATION_REQUIRED = "authentication_required"
    AUTHENTICATION_FAILED = "authentication_failed"
    UNSUPPORTED_PLATFORM = "unsupported_platform"
    BELOW_FLOOR = "below_floor"
    VERSION_COMMAND_FAILED = "version_command_failed"
    VERSION_UNREADABLE = "version_unreadable"
    MODEL_DISCOVERY_FAILED = "model_discovery_failed"
    AGENT_DISCOVERY_FAILED = "agent_discovery_failed"
    SDK_MISSING = "sdk_missing"
    SDK_VERSION_MISMATCH = "sdk_version_mismatch"
    UNSUPPORTED_SETTING = "unsupported_setting"
    CONFLICTING_SETTINGS = "conflicting_settings"
    PROVIDER_RELAY_FAILED = "provider_relay_failed"
    NO_MODEL = "no_model"
    MODEL_WITHOUT_PROVIDER = "model_without_provider"
    MCP_SERVERS_UNSUPPORTED = "mcp_servers_unsupported"
    MCP_SERVER_UNREACHABLE = "mcp_server_unreachable"
    NOT_PROBED = "not_probed"


class TimeoutReason(StrEnum):
    """What took too long: ``details["reason"]`` of a ``runtime_timeout`` that says so."""

    PROBE = "probe"
    START = "start"
    RESUME = "resume"


class HarnessSetting(StrEnum):
    """What a refused configuration names: a ``HarnessConfiguration`` field, or a part
    of its model, the provider before the slash or a parameter in Cursor's brackets."""

    EFFORT = "effort"
    MODE = "mode"
    MODEL = "model"
    MODEL_PARAMETER = "model_parameter"
    PROVIDER = "provider"
    SERVICE_TIER = "service_tier"
    YOLO = "yolo"
