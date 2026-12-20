"""doubao2api — browser worker that speaks Doubao's private web protocol.

Why a browser at all: ``/chat/completion`` is guarded by ByteDance's
``shark_admin`` risk control. A plain HTTP client is rejected with
``STREAM_ERROR 710022004 / verify.slide`` no matter how valid the cookies are,
because the request must come from a page that carries a real device identity
(``device_id``, ``fp``, ``tea_uuid``, ``web_id``, ``web_tab_id``) and a browser
fingerprint.

Two execution modes live side by side here:
  1. ``fetch`` (default for Seedream image & chat turns): builds the exact JSON
     payload (including ``chat_ability`` for model + aspect-ratio selection and
     ``need_create_conversation: true`` for per-request isolation) and runs
     ``fetch('/chat/completion?...')`` non-blockingly inside the trusted page.
  2. ``ui`` (default for ``work`` credit turns, and fallback in ``auto`` mode):
     starts a fresh conversation in the page, switches tabs/menus as needed,
     and submits through the composer.
"""

from __future__ import annotations

import json
import os
import random
import re
import threading
import time
import uuid
from typing import Any, Callable
from urllib.parse import parse_qs, urlencode, urlsplit

# Private copy of Camoufox next to this file so we never contend with
# AIStudio2API's runtime\camoufox on upgrades.
CAMOUFOX_EXE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                            "camoufox", "camoufox.exe")
DOUBAO_HOME = "https://www.doubao.com/chat/"
DOUBAO_COMPLETION_URL = "https://www.doubao.com/chat/completion"

DEFAULT_BOT_ID = "7338286299411103781"

# Persistent Camoufox profile (device identity + cookies survive restarts).
DEFAULT_USER_DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                     "data", "browser_profile")

# Extra tabs opened on demand for concurrent requests are closed automatically
# after this many idle seconds; tab #1 (index 0) stays warm for instant response.
EXTRA_TAB_IDLE_SECONDS = 300.0

# Safe Firefox memory/cache caps that preserve anti-bot/fingerprint coherence
# while keeping browser_profile/cache2 small and preventing spare idle processes.
CAMOUFOX_MEMORY_PREFS: dict[str, Any] = {
    "browser.cache.disk.smart_size.enabled": False,
    "browser.cache.disk.capacity": 65536,       # 64 MB disk cache cap (KB)
    "browser.cache.disk.max_entry_size": 8192,  # 8 MB single-entry cap (KB)
    "browser.cache.memory.capacity": 32768,     # 32 MB memory cache cap (KB)
    "browser.cache.memory.max_entry_size": 4096,
    "browser.sessionhistory.max_total_viewers": 0,
    "dom.ipc.processPrelaunch.enabled": False,
    "dom.ipc.processCount": 2,
    "dom.ipc.processCount.webIsolated": 2,
    "network.prefetch-next": False,
    "network.dns.disablePrefetch": True,
    "network.predictor.enabled": False,
    "media.memory_cache_max_size": 8192,        # 8 MB (KB)
    "media.cache_size": 16384,                  # 16 MB (KB)
    "browser.tabs.unloadOnLowMemory": True,
    "javascript.options.mem.high_water_mark": 96,
}

# block_type values observed in the SSE stream
BLOCK_TEXT = 10000
BLOCK_THINKING = 10040
BLOCK_CREATION = 2074

# How long a 710022004 hit on the fetch path keeps us on the UI path. Upstream
# risk control burns a "device score" per rejected fetch; 30 minutes plus the
# cooldown ladder is enough for it to decay.
FETCH_RISK_BYPASS_SECONDS = 1800.0

# Free-image prompts that do not start with an explicit drawing verb get one,
# so Doubao's web app does not answer them as ordinary chat.
IMAGE_PROMPT_PREFIX = "请只生成1张图片："
_IMAGE_PROMPT_VERBS = (
    "生成图片", "生成一张", "请只生成1张", "只生成1张", "帮我画", "帮忙画", "请画", "画一", "画个", "画张",
    "draw", "generate", "create an image", "create a picture", "paint",
    "make an image", "render an image",
)
_ZH_SINGLE_IMAGE_PREFIXES = (
    "请只生成1张", "请只生成一张", "只生成1张", "只生成一张", "生成一张", "只画一张", "只画1张",
)


class DoubaoError(RuntimeError):
    def __init__(self, message: str, code: int | str | None = None,
                 risk_control: bool = False, transport: str = "",
                 decision: Any = None):
        super().__init__(message)
        self.code = code
        self.risk_control = risk_control
        # Which channel produced the failure ("fetch" / "ui"). Kept separate from
        # risk_control so the server can show it in the failed request record.
        self.transport = transport or ""
        # Raw upstream "decision" blob (e.g. {"type": "verify", ...}), used to
        # explain 710022004 without dumping the whole SSE frame.
        self.decision = decision


def _format_upstream_error(err: dict) -> str:
    """Human-readable upstream error, with a short decision summary appended."""
    code = err.get("code")
    message = str(err.get("message") or "")[:180]
    text = "豆包上游错误 %s: %s" % (code, message)
    summary = _summarize_decision(err.get("decision"))
    if summary:
        # Keep the decision visible: only the message part is trimmed above.
        text = "%s [decision=%s]" % (text, summary)
    return text[:400]


def _parse_decision(decision: Any) -> Any:
    """Decode JSON-encoded upstream decision strings into Python objects when possible."""
    if isinstance(decision, str):
        s = decision.strip()
        if s[:1] in "{[":
            try:
                return json.loads(s)
            except ValueError:
                return decision
    return decision


def _summarize_decision(decision: Any) -> str:
    """Compact, log-safe digest of an upstream ``decision`` payload."""
    if not decision:
        return ""
    parsed = _parse_decision(decision)
    if isinstance(parsed, str):
        return parsed.strip()[:120]
    if isinstance(parsed, dict):
        kind = str(parsed.get("type") or parsed.get("decision_type") or "").strip()
        parts = [kind] if kind else []
        for key in ("subtype", "sub_type", "from", "scene", "reason", "desc", "message", "name"):
            value = parsed.get(key)
            if isinstance(value, (str, int, float)) and str(value).strip():
                parts.append("%s:%s" % (key, str(value).strip()[:48]))
                if len(parts) >= 3:
                    break
        if not parts:
            try:
                parts.append(json.dumps(parsed, ensure_ascii=False)[:100])
            except (TypeError, ValueError):
                parts.append(str(parsed)[:100])
        return " ".join(parts)[:120]
    return str(parsed)[:120]


def _is_target_closed_error(exc: BaseException) -> bool:
    """True when Playwright reports that a page, context, or browser died."""
    name = type(exc).__name__.lower()
    if "targetclosed" in name:
        return True
    msg = str(exc).lower()
    return any(
        needle in msg
        for needle in (
            "target page, context or browser has been closed",
            "browser has been closed",
            "context has been closed",
            "connection closed while reading from the driver",
            "pipe closed",
        )
    )


def _needs_image_prefix(prompt: str) -> bool:
    """True when a free-image prompt lacks an explicit drawing instruction."""
    text = (prompt or "").lstrip()
    if not text:
        return False
    lowered = text.lower()
    for verb in _IMAGE_PROMPT_VERBS:
        if lowered.startswith(verb):
            return False
    return True


BUILD_BODY_JS = r"""
({prompt, conversationId, sectionId, botId, modelItemKey}) => {
  const uid = () => (crypto.randomUUID ? crypto.randomUUID() :
    'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, c => {
      const r = Math.random() * 16 | 0;
      return (c === 'x' ? r : (r & 0x3 | 0x8)).toString(16);
    }));
  const now = Date.now();
  const newConversation = !conversationId;
  return JSON.stringify({
    client_meta: {
      local_conversation_id: "local_" + String(now).slice(0, 16),
      conversation_id: conversationId || "",
      bot_id: botId,
      last_section_id: sectionId || "",
      last_message_index: null,
      local_permissions: [
        {permission_name: "ACCESS_COARSE_LOCATION", status: 3},
        {permission_name: "ACCESS_FINE_LOCATION", status: 3},
        {permission_name: "ACCESS_BACKGROUND_LOCATION", status: 3}
      ]
    },
    messages: [{
      local_message_id: uid(),
      content_block: [{
        block_type: 10000,
        content: {text_block: {text: prompt, icon_url: "", icon_url_dark: "", summary: ""},
                  pc_event_block: ""},
        block_id: uid(), parent_id: "", meta_info: [], extra_info: {}, append_fields: []
      }],
      message_status: 0
    }],
    option: {
      send_message_scene: "", create_time_ms: now, collect_id: "", is_audio: false,
      answer_with_suggest: false, agent_mode: 2, tts_switch: false, need_deep_think: 0,
      click_clear_context: false, from_suggest: false, is_regen: false, is_replace: false,
      is_from_click_option: false, is_from_click_softlink: false, disable_sse_cache: false,
      select_text_action: "", is_select_text: false, resend_for_regen: false, scene_type: 0,
      unique_key: uid(), start_seq: 0,
      need_create_conversation: newConversation,
      conversation_init_option: {need_ack_conversation: true},
      conversation_init_ext: {model_item_key: modelItemKey, reasoning_effort: "3", mode_id: "1"},
      regen_query_id: [], edit_query_id: [], regen_instruction: "",
      no_replace_for_regen: false, message_from: 0,
      shared_app_name: "", shared_app_id: "",
      sse_recv_event_options: {support_chunk_delta: true},
      support_lazy_fetch_stream: true, is_ai_playground: false, is_old_user: true,
      general_task_param: {server_do_compare: true},
      recovery_option: {is_recovery: false, req_create_time_sec: Math.floor(now / 1000),
                        append_sse_event_scene: 0},
      message_storage_type: 0, related_deleted_message_ids: {}, connector_info_list: [],
      model_config: {model_item_key: modelItemKey, model_extra_params: {}, reasoning_effort: 3},
      aggregate_params: {
        mention_skill_list: "[]", mention_plugin_list: "[]", mention_ext: "[{}]",
        conversation_mode: "1", mode_id: "1", model_item_key: modelItemKey,
        agent_mode: "2", reasoning_effort: "3", provider_id: ""
      },
      conversation_mode: 1
    },
    user_context: [],
    ext: {
      agent_mode: "2", use_deep_think: "0", sub_conv_firstmet_type: "1",
      general_task_param: "{\"server_do_compare\":true}", collection_id: "",
      is_finish: "1", conversation_init_option: "{\"need_ack_conversation\":true}",
      commerce_credit_config_enable: "0"
    }
  });
}
"""

# Selecting a model in the image composer's 模型 dropdown adds a top-level
# `chat_ability` block, which pins both the Seedream backend and aspect ratio:
#   - ability_param is a JSON *string*, not an object
#   - inner ability_type is 1, outer ability_type is 3 (image creation)
#   - model_item_key / agent_mode / reasoning_effort / mode_id must be ""
BUILD_IMAGE_BODY_JS = r"""
({prompt, model, ratio, conversationId, sectionId, botId}) => {
  const uid = () => (crypto.randomUUID ? crypto.randomUUID() :
    'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, c => {
      const r = Math.random() * 16 | 0;
      return (c === 'x' ? r : (r & 0x3 | 0x8)).toString(16);
    }));
  const now = Date.now();
  const newConversation = !conversationId;
  const cleanPrompt = /^(?:生成图片[：:])\s*/.test(prompt) ? prompt.replace(/^(?:生成图片[：:])\s*/, "") : prompt;
  const messageText = "生成图片：" + cleanPrompt;
  const abilityParam = JSON.stringify({
    ability_param: {
      model: model,
      ratio: ratio || "auto",
      transparent: "false",
      input_box_content: {
        user_input_content: cleanPrompt,
        reply_message_format: "生成图片：%s"
      }
    },
    ability_type: 1
  });
  return JSON.stringify({
    client_meta: {
      local_conversation_id: "local_" + String(now).slice(0, 16),
      conversation_id: conversationId || "",
      bot_id: botId,
      last_section_id: sectionId || "",
      last_message_index: null,
      local_permissions: [
        {permission_name: "ACCESS_COARSE_LOCATION", status: 3},
        {permission_name: "ACCESS_FINE_LOCATION", status: 3},
        {permission_name: "ACCESS_BACKGROUND_LOCATION", status: 3}
      ]
    },
    messages: [{
      local_message_id: uid(),
      content_block: [{
        block_type: 10000,
        content: {text_block: {text: messageText, icon_url: "", icon_url_dark: "", summary: ""},
                  pc_event_block: ""},
        block_id: uid(), parent_id: "", meta_info: [], extra_info: {}, append_fields: []
      }],
      message_status: 0
    }],
    option: {
      send_message_scene: "", create_time_ms: now, collect_id: "", is_audio: false,
      answer_with_suggest: false, agent_mode: 2, tts_switch: false, need_deep_think: 0,
      click_clear_context: false, from_suggest: false, is_regen: false, is_replace: false,
      is_from_click_option: false, is_from_click_softlink: false, disable_sse_cache: false,
      select_text_action: "", is_select_text: false, resend_for_regen: false, scene_type: 0,
      unique_key: uid(), start_seq: 0,
      need_create_conversation: newConversation,
      conversation_init_option: {need_ack_conversation: true},
      regen_query_id: [], edit_query_id: [], regen_instruction: "",
      no_replace_for_regen: false, message_from: 0,
      shared_app_name: "", shared_app_id: "",
      sse_recv_event_options: {support_chunk_delta: true},
      support_lazy_fetch_stream: true, is_ai_playground: false, is_old_user: true,
      general_task_param: {server_do_compare: true},
      recovery_option: {is_recovery: false, req_create_time_sec: Math.floor(now / 1000),
                        append_sse_event_scene: 0},
      message_storage_type: 0, related_deleted_message_ids: {}, connector_info_list: [],
      model_config: {model_item_key: "", model_extra_params: {}},
      aggregate_params: {
        mention_skill_list: "[]", mention_plugin_list: "[]", mention_ext: "[{}]",
        conversation_mode: "1", mode_id: "", model_item_key: "",
        agent_mode: "", reasoning_effort: "", provider_id: ""
      },
      conversation_mode: 1
    },
    chat_ability: {
      ability_type: 3,
      ability_param: abilityParam
    },
    user_context: [],
    ext: {
      answer_with_suggest: "0",
      sub_conv_firstmet_type: "1",
      general_task_param: "{\"server_do_compare\":true}",
      collection_id: "",
      is_finish: "1",
      conversation_init_option: "{\"need_ack_conversation\":true}",
      commerce_credit_config_enable: "0"
    }
  });
}
"""

WORK_MODEL = "person-deepseek-v4-1-flash-261017"
WORK_REASONING_EFFORT = 3
WORK_EFFORT_LEVELS = {"low": 3, "medium": 4, "high": 5, "extra_high": 6, "max": 7}
WORK_EFFORT_NAMES = {v: k for k, v in WORK_EFFORT_LEVELS.items()}

GRACE_SECONDS = 45.0
PREP_ALLOWANCE = 90.0

BUILD_WORK_BODY_JS = r"""
({conversationId, sectionId, botId, modelKey, reasoningEffort, messageText}) => {
  const uid = () => (crypto.randomUUID ? crypto.randomUUID() :
    'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, c => {
      const r = Math.random() * 16 | 0;
      return (c === 'x' ? r : (r & 0x3 | 0x8)).toString(16);
    }));
  const now = Date.now();
  const messageId = uid();
  const newConversation = !conversationId;
  const agentTaskParam = {
    runtime_type: 1, folder_name: "", device_name: "",
    workspace: "", local_app_id: "", local_device_id: ""
  };
  const generalTask = {
    action: 0,
    thread_local_message_id: [messageId],
    project_id: "",
    runtime_type: 1,
    agent_task_param: agentTaskParam,
    server_do_compare: true
  };
  const initOption = {project_id: "", need_ack_conversation: true};
  return JSON.stringify({
    client_meta: {
      local_conversation_id: "local_" + String(now).slice(0, 16),
      conversation_id: conversationId || "",
      bot_id: botId,
      last_section_id: sectionId || "",
      last_message_index: null,
      local_permissions: [
        {permission_name: "ACCESS_COARSE_LOCATION", status: 3},
        {permission_name: "ACCESS_FINE_LOCATION", status: 3},
        {permission_name: "ACCESS_BACKGROUND_LOCATION", status: 3}
      ]
    },
    messages: [{
      local_message_id: messageId,
      content_block: [{
        block_type: 10000,
        content: {text_block: {text: messageText, icon_url: "", icon_url_dark: "", summary: ""},
                  pc_event_block: ""},
        block_id: uid(), parent_id: "", meta_info: [], extra_info: {}, append_fields: []
      }],
      message_status: 0
    }],
    option: {
      send_message_scene: "", create_time_ms: now, collect_id: "", is_audio: false,
      answer_with_suggest: false, agent_mode: 1, tts_switch: false, need_deep_think: 10001,
      click_clear_context: false, from_suggest: false, is_regen: false, is_replace: false,
      is_from_click_option: false, is_from_click_softlink: false, disable_sse_cache: false,
      select_text_action: "", is_select_text: false, resend_for_regen: false, scene_type: 0,
      unique_key: uid(), start_seq: 0,
      need_create_conversation: newConversation,
      conversation_init_option: initOption,
      conversation_init_ext: {
        agent_task_param: JSON.stringify(agentTaskParam),
        model_item_key: modelKey,
        reasoning_effort: String(reasoningEffort),
        mode_id: "3"
      },
      regen_query_id: [], edit_query_id: [], regen_instruction: "",
      no_replace_for_regen: false, message_from: 0,
      shared_app_name: "", shared_app_id: "",
      sse_recv_event_options: {support_chunk_delta: true},
      support_lazy_fetch_stream: true, is_ai_playground: false, is_old_user: true,
      general_task_param: generalTask,
      recovery_option: {is_recovery: false, req_create_time_sec: Math.floor(now / 1000),
                        append_sse_event_scene: 0},
      message_storage_type: 0, related_deleted_message_ids: {}, connector_info_list: [],
      model_config: {
        model_item_key: modelKey,
        model_extra_params: {memory_profile: "300k_230", total_window_size: "300000"},
        reasoning_effort: reasoningEffort
      },
      aggregate_params: {
        mention_skill_list: "[]", mention_plugin_list: "[]", mention_ext: "[{}]",
        conversation_mode: "2", mode_id: "3", model_item_key: modelKey,
        agent_mode: "1", reasoning_effort: String(reasoningEffort), provider_id: ""
      },
      conversation_mode: 2
    },
    user_context: [],
    ext: {
      general_task_param: JSON.stringify(generalTask),
      use_deep_think: "10001",
      agent_mode: "1",
      conversation_init_option: JSON.stringify(initOption),
      sub_conv_firstmet_type: "1",
      collection_id: "",
      is_finish: "1",
      commerce_credit_config_enable: "0"
    }
  });
}
"""

# Start fetch() asynchronously inside the tab so Playwright's sync API returns
# immediately and multiple tabs can run requests in parallel.
START_FETCH_JS = r"""
({url, body, timeoutMs, reqId}) => {
  if (window.__dbfetch && window.__dbfetch.ctrl) {
    try { window.__dbfetch.ctrl.abort(); } catch (e) {}
  }
  const ctrl = new AbortController();
  const state = {
    id: reqId,
    done: false,
    status: 0,
    body: "",
    error: "",
    chunks: 0,
    endedEventAt: 0,
    ctrl: ctrl
  };
  window.__dbfetch = state;
  const timer = setTimeout(() => ctrl.abort("timeout"), timeoutMs);
  (async () => {
    try {
      const r = await fetch(url, {
        method: "POST",
        headers: {"content-type": "application/json", "agw-js-conv": "str, str"},
        credentials: "include",
        body: body,
        signal: ctrl.signal
      });
      state.status = r.status;
      if (!r.ok) {
        const errText = (await r.text()).slice(0, 2000);
        state.error = "HTTP " + r.status + ": " + errText;
        state.done = true;
        return;
      }
      const reader = r.body.getReader();
      const dec = new TextDecoder();
      let sseTail = "";
      const endEventRe = /(?:^|\r?\n)event:\s*(?:SSE_REPLY_END|STREAM_ERROR)(?:\r?\n|$)/;
      while (true) {
        const {done, value} = await reader.read();
        if (done) break;
        const piece = dec.decode(value, {stream: true});
        state.body += piece;
        state.chunks += 1;
        if (!state.endedEventAt) {
          sseTail = (sseTail + piece).slice(-256);
          if (endEventRe.test(sseTail)) {
            state.endedEventAt = Date.now();
          }
        }
        if (state.body.length > 4000000) {
          try { ctrl.abort("size_limit"); } catch (e) {}
          break;
        }
      }
      state.body += dec.decode();
    } catch (e) {
      if (!state.endedEventAt) {
        state.error = String(e);
      }
    } finally {
      clearTimeout(timer);
      state.done = true;
    }
  })();
  return true;
}
"""

POLL_FETCH_JS = r"""
({reqId, offset}) => {
  const s = window.__dbfetch;
  if (!s || s.id !== reqId) {
    return {missing: true, done: true, error: "fetch state lost", offset: offset, delta: ""};
  }
  if (!s.done && s.endedEventAt && (Date.now() - s.endedEventAt) > 1500) {
    try { s.ctrl.abort(); } catch (e) {}
    s.done = true;
  }
  const total = s.body.length;
  const delta = total > offset ? s.body.slice(offset) : "";
  return {
    done: s.done,
    status: s.status,
    error: s.error,
    chunks: s.chunks,
    offset: total,
    delta: delta
  };
}
"""

ABORT_FETCH_JS = r"""
({reqId, reason}) => {
  const s = window.__dbfetch;
  if (s && (!reqId || s.id === reqId) && s.ctrl) {
    try { s.ctrl.abort(reason || "cancelled"); } catch (e) {}
    s.done = true;
    return true;
  }
  return false;
}
"""


def _norm_prompt(text: str) -> str:
    """Collapse all whitespace so prompts compare independent of formatting."""
    return "".join((text or "").split())


def _text_from_body(raw: str) -> str:
    """Extract the user's message text from a /chat/completion JSON body."""
    try:
        payload = json.loads(raw)
        blocks = payload["messages"][0]["content_block"]
    except Exception:
        return ""
    for block in blocks or []:
        if not isinstance(block, dict) or block.get("block_type") != 10000:
            continue
        text = ((block.get("content") or {}).get("text_block") or {}).get("text")
        if text:
            return text
    return ""


def _image_ability_from_body(raw: str) -> tuple[str, str] | None:
    """Return (model, ratio) pinned by the composer's chat_ability block, or None."""
    try:
        payload = json.loads(raw)
    except Exception:
        return None
    ability = payload.get("chat_ability") if isinstance(payload, dict) else None
    if not isinstance(ability, dict):
        return None
    param = ability.get("ability_param")
    if isinstance(param, str):
        try:
            param = json.loads(param)
        except Exception:
            return None
    if not isinstance(param, dict):
        return None
    inner = param.get("ability_param") if isinstance(param.get("ability_param"), dict) else param
    model = str(inner.get("model") or "").strip()
    ratio = str(inner.get("ratio") or "").strip()
    if not model:
        return None
    return model, ratio


# Ratio buttons shown in the 图片生成 composer's ratio popover.
UI_RATIO_LABELS = {"9:21", "9:16", "2:3", "3:4", "1:1", "4:3", "3:2", "16:9", "21:9"}


def _bot_id_from_body(raw: str) -> str:
    try:
        payload = json.loads(raw)
        bid = ((payload.get("client_meta") or {}).get("bot_id") or "").strip()
        return bid
    except Exception:
        return ""


def parse_sse(raw: str) -> list[dict]:
    """Split a text/event-stream payload into {event, data} records."""
    events = []
    normalized = (raw or "").replace("\r\n", "\n")
    for block in normalized.split("\n\n"):
        event = None
        data_lines = []
        for line in block.splitlines():
            if line.startswith("event:"):
                event = line[6:].strip()
            elif line.startswith("data:"):
                data_lines.append(line[5:].strip())
        if not data_lines:
            continue
        payload = "\n".join(data_lines)
        try:
            parsed = json.loads(payload)
        except json.JSONDecodeError:
            parsed = payload
        events.append({"event": event, "data": parsed})
    return events


_RC_GEN_ID_RE = re.compile(r"rc_gen_image/([^~/?#.]+)")


def _image_identity(url: str) -> str:
    """Return a stable canonical identity for a Doubao generated image URL.

    Doubao re-signs query tokens (x-expires/x-signature), rotates CDN hosts
    (p3/p9/p26), and swaps ~tplv-... watermark/preview suffixes for the same
    generated image. Comparing raw i.src strings treats a refreshed or
    unwatermarked variant of the previous turn's image as brand new.
    """
    if not url:
        return ""
    m = _RC_GEN_ID_RE.search(url)
    if m:
        return "rc_gen_image/" + m.group(1)
    return url.split("?", 1)[0].split("~", 1)[0]


def extract_images(events: list[dict]) -> list[dict]:
    """Pull generated images out of the SSE stream (both block 2074 and 10084)."""
    found: dict[str, dict] = {}

    def take(image: dict, item_id: str | None, *, from_creation: bool = False) -> None:
        if not isinstance(image, dict):
            return
        ori = image.get("image_ori") or image.get("image_ori_raw") or {}
        preview = image.get("image_preview") or {}
        thumb = image.get("image_thumb") or {}
        ori_url = ori.get("url") or preview.get("url")
        url = ori_url or thumb.get("url")
        if not url:
            return
        width = ori.get("width") or preview.get("width") or thumb.get("width") or 0
        height = ori.get("height") or preview.get("height") or thumb.get("height") or 0
        # Only drop dimension-less thumbnails inside creation_block; outside creation_block,
        # ignore avatars/icons (e.g. 320x320 bot avatars with missing metadata) unless
        # they carry rc_gen_image or real generated-image dimensions (>= 400px).
        if from_creation:
            if not ori_url and (not width or not height):
                return
        else:
            is_gen_url = "rc_gen_image" in url
            if not is_gen_url and (width < 400 or height < 400):
                return
        key = image.get("key") or item_id or url
        found[key] = {
            "url": url,
            "key": image.get("key"),
            "width": width or None,
            "height": height or None,
            "id": item_id,
        }

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            image = node.get("image")
            if isinstance(image, dict):
                take(image, node.get("id"), from_creation=False)
            creation = node.get("creation_block")
            if isinstance(creation, dict):
                for item in creation.get("creations") or []:
                    if isinstance(item, dict):
                        take(item.get("image") or {}, item.get("id"), from_creation=True)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    for ev in events:
        walk(ev.get("data"))
    return list(found.values())


def _event_text_pieces(ev: dict) -> tuple[list[str], list[str], str]:
    """Extract (block_pieces, delta_pieces, brief) from a single SSE event."""
    blocks: list[str] = []
    deltas: list[str] = []
    brief = ""
    name = ev.get("event")
    data = ev.get("data")
    if not isinstance(data, dict):
        return blocks, deltas, brief
    if name == "CHUNK_DELTA" and "text" in data and data["text"]:
        deltas.append(data["text"])
        return blocks, deltas, brief
    if name == "SSE_REPLY_END":
        attr = data.get("msg_finish_attr") or {}
        if attr.get("brief"):
            brief = attr["brief"]
        return blocks, deltas, brief
    if name == "FULL_MSG_NOTIFY":
        return blocks, deltas, brief
    for block in ((data.get("content") or {}).get("content_block") or []):
        if block.get("block_type") == BLOCK_TEXT:
            piece = ((block.get("content") or {}).get("text_block") or {}).get("text")
            if piece:
                blocks.append(piece)
    for patch_op in (data.get("patch_op") or []):
        value = (patch_op or {}).get("patch_value") or {}
        for block in (value.get("content_block") or []):
            if block.get("block_type") == BLOCK_TEXT:
                piece = ((block.get("content") or {}).get("text_block") or {}).get("text")
                if piece:
                    blocks.append(piece)
    return blocks, deltas, brief


def _merge_block_pieces(pieces: list[str]) -> str:
    """Merge content_block/patch_op pieces without duplicating full-snapshot updates."""
    acc = ""
    for piece in pieces:
        if not piece:
            continue
        if not acc:
            acc = piece
        elif piece == acc or piece in acc:
            continue
        elif piece.startswith(acc):
            acc = piece
        else:
            acc += piece
    return acc


def extract_text(events: list[dict]) -> str:
    """Collect the assistant's reply from SSE events without duplicating delta + block text."""
    deltas: list[str] = []
    blocks: list[str] = []
    brief = ""
    for ev in events:
        b, d, br = _event_text_pieces(ev)
        blocks.extend(b)
        deltas.extend(d)
        if br:
            brief = br
    # Doubao frequently streams CHUNK_DELTA and ALSO mirrors the same text inside
    # patch_op/content_block snapshots. Prefer CHUNK_DELTA when present; otherwise
    # deduplicate block snapshots.
    if deltas:
        return "".join(deltas)
    body = _merge_block_pieces(blocks)
    return body or brief


def find_error(events: list[dict]) -> dict | None:
    for ev in events:
        data = ev.get("data")
        if isinstance(data, dict) and data.get("error_code"):
            extra = data.get("extra") or {}
            return {
                "code": data.get("error_code"),
                "message": data.get("error_msg"),
                "decision": extra.get("decision"),
            }
    return None


def extract_conv_meta(events: list[dict]) -> tuple[str, str]:
    """Extract latest non-empty (conversation_id, section_id) from SSE events."""
    conv_id = ""
    section_id = ""

    def walk(node: Any) -> None:
        nonlocal conv_id, section_id
        if isinstance(node, dict):
            cid = node.get("conversation_id")
            if isinstance(cid, str) and cid:
                conv_id = cid
            sid = node.get("section_id")
            if isinstance(sid, str) and sid:
                section_id = sid
            for val in node.values():
                if isinstance(val, (dict, list)):
                    walk(val)
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    walk(item)

    for ev in events:
        walk(ev.get("data"))
    return conv_id, section_id


def _is_risk_error(err: dict) -> bool:
    code = err.get("code")
    msg = str(err.get("message") or "").lower()
    decision = _parse_decision(err.get("decision"))
    if code in (710022004, 710022002):
        return True
    if isinstance(decision, dict) and decision.get("type") == "verify":
        return True
    return any(
        kw in msg
        for kw in ("rate limit", "verify", "访问频繁", "请求过于频繁", "操作过于频繁", "限流")
    )


class WorkerPage:
    """One isolated browser context + tab."""

    def __init__(self, index: int, page):
        self.index = index
        self.page = page
        self.context = None
        self.responses: list = []
        self.fallback_responses: list = []
        self.finished_req_ids: set[int] = set()
        self.query_template: dict[str, str] | None = None
        self.query_template_passive: bool = False
        self.web_tab_id: str = str(uuid.uuid4())
        self.bot_id: str = ""
        self.work_mode = False
        self.effort: str | None = None
        self.turns = 0
        self.thread_turns: int = 0
        self.thread_kind: str | None = None
        self.thread_key: str = ""
        self.seen_image_keys: set[str] = set()
        self.fetch_conv_id: str = ""
        self.fetch_section_id: str = ""
        self.fetch_thread_turns: int = 0
        self.fetch_thread_kind: str | None = None
        self.fetch_thread_key: str = ""
        self.busy = False
        self.pending_prompt: str | None = None
        self.active_task_id: str | None = None
        self.active_mode: str | None = None
        self.active_model: str | None = None
        self.active_started: float | None = None
        self.last_used_at: float = time.time()
        # UI image guard: expected {"model", "ratio"} for the next completion
        # request; the route handler aborts the request when it does not match.
        self.ui_guard: dict | None = None
        self.ui_guard_violation: str | None = None
        self.ui_guard_seen: tuple[str, str] | None = None

    def reset_fetch_thread(self) -> None:
        self.fetch_conv_id = ""
        self.fetch_section_id = ""
        self.fetch_thread_turns = 0
        self.fetch_thread_kind = None
        self.fetch_thread_key = ""

    def reset_ui_thread(self) -> None:
        self.thread_kind = None
        self.thread_turns = 0
        self.thread_key = ""
        self.seen_image_keys.clear()


class DoubaoWorker:
    """Owns one Camoufox browser and a pool of isolated tabs; auto-recovers on crash."""

    def __init__(self, session: dict, headless: bool = True,
                 camouflage_exe: str | None = None,
                 log: Callable[[str], None] | None = None,
                 pages: int = 2,
                 transport: str = "auto",
                 auto_restart: bool = True,
                 reuse_conversation: bool = False,
                 reuse_max_turns: int = 20,
                 inject_single_image_guard: bool = True,
                 user_data_dir: str | None = DEFAULT_USER_DATA_DIR):
        self._session = session
        self._headless = headless
        self._exe = camouflage_exe or CAMOUFOX_EXE
        self._log = log or (lambda msg: None)
        self._page_count = max(1, pages)
        self.transport = transport if transport in ("auto", "fetch", "ui") else "auto"
        self.auto_restart = auto_restart
        self.reuse_conversation = bool(reuse_conversation)
        self.reuse_max_turns = max(0, int(reuse_max_turns))
        self.inject_single_image_guard = bool(inject_single_image_guard)
        # Persistent profile keeps device_id/fp/cookies across restarts, which is
        # the single biggest factor in avoiding 710022004.
        self._user_data_dir = user_data_dir or DEFAULT_USER_DATA_DIR
        self._persistent = True

        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._queue: list[tuple[dict, threading.Event]] = []
        self._queue_lock = threading.Lock()

        self._playwright = None
        self._browser = None
        self._context = None
        self._slots: list[WorkerPage] = []
        self._inflight: list[dict] = []
        self._query_template: dict[str, str] | None = None
        self._query_template_passive: bool = False
        self._bot_id: str = DEFAULT_BOT_ID
        # Set when fetch trips 710022004; while now < this, auto mode uses UI.
        self._fetch_blocked_until: float = 0.0
        self._next_grow_at: float = 0.0

        self.state: str = "stopped"   # stopped | starting | ready | crashed
        self.started_at: float | None = None
        self.ready_at: float | None = None
        self.last_error: str | None = None
        self.crash_count: int = 0
        self.restart_count: int = 0

    @property
    def is_ready(self) -> bool:
        return bool(self._thread and self._thread.is_alive() and self._ready.is_set()
                    and self.state == "ready")

    # -- lifecycle ---------------------------------------------------------

    def start(self, wait: bool = False, timeout: float = 180.0) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._ready.clear()
        self._stop.clear()
        self.last_error = None
        self.state = "starting"
        self.started_at = time.time()
        self.ready_at = None
        self._thread = threading.Thread(target=self._supervisor,
                                        name="doubao-worker", daemon=True)
        self._thread.start()
        if wait and not self._ready.wait(timeout=timeout):
            raise DoubaoError("浏览器在 %.0f 秒内未完成启动: %s"
                              % (timeout, self.last_error or "仍在加载"))

    def stop(self) -> None:
        self._stop.set()
        with self._queue_lock:
            for task, done in self._queue:
                task["error"] = "服务已停止"
                done.set()
            self._queue.clear()
        if self._thread:
            self._thread.join(timeout=18)
        self._ready.clear()
        self.state = "stopped"

    def update_runtime_options(self, *, transport: str | None = None,
                               auto_restart: bool | None = None,
                               reuse_conversation: bool | None = None,
                               reuse_max_turns: int | None = None,
                               inject_single_image_guard: bool | None = None) -> None:
        if transport in ("auto", "fetch", "ui"):
            self.transport = transport
        if auto_restart is not None:
            self.auto_restart = bool(auto_restart)
        if reuse_conversation is not None:
            self.reuse_conversation = bool(reuse_conversation)
        if reuse_max_turns is not None:
            self.reuse_max_turns = max(0, int(reuse_max_turns))
        if inject_single_image_guard is not None:
            self.inject_single_image_guard = bool(inject_single_image_guard)

    def clear_fetch_bypass(self) -> None:
        self._fetch_blocked_until = 0.0

    def status_snapshot(self) -> dict:
        now = time.time()
        slots = []
        for s in list(self._slots):
            slots.append({
                "index": s.index + 1,
                "busy": s.busy,
                "has_identity": bool(s.query_template or self._query_template),
                "turns": s.turns,
                "thread_turns": max(s.thread_turns, s.fetch_thread_turns),
                "fetch_thread_turns": s.fetch_thread_turns,
                "work_mode": s.work_mode,
                "task_id": s.active_task_id,
                "mode": s.active_mode,
                "model": s.active_model,
                "elapsed_s": round(now - s.active_started, 1) if s.busy and s.active_started else 0,
                "idle_s": 0 if s.busy else int(max(0.0, now - s.last_used_at)),
            })
        with self._queue_lock:
            queued = len(self._queue)
        return {
            "state": self.state,
            "ready": self.is_ready,
            "headless": self._headless,
            "transport": self.transport,
            "auto_restart": self.auto_restart,
            "reuse_conversation": self.reuse_conversation,
            "reuse_max_turns": self.reuse_max_turns,
            "fetch_bypass_remaining_s": max(0, int(self._fetch_blocked_until - now)),
            "persistent_profile": getattr(self, "_persistent", True),
            "dynamic_tabs": True,
            "idle_reap_seconds": int(EXTRA_TAB_IDLE_SECONDS),
            "tabs_open": len(slots),
            "tabs_target": self._page_count,
            "tabs_busy": sum(1 for s in slots if s["busy"]),
            "queue_depth": queued,
            "has_identity": bool(self._query_template),
            "started_at": int(self.started_at) if self.started_at else None,
            "ready_at": int(self.ready_at) if self.ready_at else None,
            "uptime_s": int(now - self.started_at) if self.started_at and self.state != "stopped" else 0,
            "last_error": self.last_error,
            "crash_count": self.crash_count,
            "restart_count": self.restart_count,
            "slots": slots,
        }

    # -- request API -------------------------------------------------------

    def complete(self, prompt: str, timeout: float = 180.0,
                 conversation_id: str = "", section_id: str = "",
                 model_item_key: str = "0", image_model: str | None = None,
                 ratio: str = "auto", ratio_forced: bool = False,
                 work: bool = False,
                 reasoning_effort: int | None = None,
                 n: int = 1,
                 on_delta: Callable[[str], None] | None = None,
                 request_id: str | None = None,
                 user: str = "",
                 fresh_conversation: bool = False,
                 cancel_event: threading.Event | None = None) -> dict:
        """Run one turn and return {events, images, text, raw_length, transport}."""
        if not self._thread or not self._thread.is_alive():
            raise DoubaoError("浏览器工作进程未运行")
        done = threading.Event()
        cancel = cancel_event or threading.Event()
        task = {
            "id": request_id or uuid.uuid4().hex[:10],
            "prompt": prompt,
            "timeout": timeout,
            "conversation_id": conversation_id,
            "section_id": section_id,
            "model_item_key": model_item_key,
            "image_model": image_model,
            "ratio": ratio or "auto",
            "ratio_forced": bool(ratio_forced),
            "work": work,
            "reasoning_effort": reasoning_effort,
            "n": max(1, int(n or 1)),
            "on_delta": on_delta,
            "user": (user or "").strip(),
            "fresh_conversation": bool(fresh_conversation),
            "_cancel": cancel,
            "result": None,
            "error": None,
            "error_code": None,
            "risk_control": False,
            "error_transport": "",
            "error_decision": None,
        }
        entry = (task, done)
        with self._queue_lock:
            self._queue.append(entry)

        outer = timeout + PREP_ALLOWANCE + GRACE_SECONDS + 60
        deadline = time.time() + outer
        while not done.wait(0.5):
            if cancel.is_set():
                with self._queue_lock:
                    try:
                        self._queue.remove(entry)
                        raise DoubaoError("客户端已取消请求")
                    except ValueError:
                        pass
            if time.time() >= deadline:
                cancel.set()
                removed_from_queue = False
                with self._queue_lock:
                    try:
                        self._queue.remove(entry)
                        removed_from_queue = True
                    except ValueError:
                        pass
                if removed_from_queue:
                    raise DoubaoError(
                        "请求排队等待超过 %.0f 秒已自动取消（未提交给豆包，未消耗额度或积分）。" % outer)
                raise DoubaoError(
                    "TIMEOUT_MAY_HAVE_IMAGE: 请求超过 %.0f 秒仍未结束。"
                    "豆包后台可能仍在继续出图并消耗积分，请先检查对话记录，不要盲目重试。" % outer)
        if task["error"]:
            raise DoubaoError(task["error"], code=task.get("error_code"),
                              risk_control=bool(task.get("risk_control")),
                              transport=task.get("error_transport") or "",
                              decision=task.get("error_decision"))
        return task["result"]

    # -- supervisor & browser lifecycle ------------------------------------

    def _supervisor(self) -> None:
        attempt = 0
        while not self._stop.is_set():
            try:
                self.state = "starting"
                self.started_at = time.time()
                self._ready.clear()
                self._boot_once()
                attempt = 0
                self._loop()
                break
            except Exception as exc:  # noqa: BLE001
                self.crash_count += 1
                self.last_error = "%s: %s" % (type(exc).__name__, exc)
                self.state = "crashed"
                self._log("浏览器进程异常退出 (%s)" % self.last_error)
                self._fail_inflight("浏览器异常中断: %s" % self.last_error)
                self._shutdown_browser()
                if self._stop.is_set() or not self.auto_restart:
                    self._ready.set()
                    break
                attempt += 1
                delay = min(30.0, 5.0 * (2 ** min(attempt - 1, 3)))
                self._log("将在 %.0f 秒后自动重启浏览器（第 %d 次恢复）" % (delay, attempt))
                if self._stop.wait(delay):
                    break
                self.restart_count += 1
                self.last_error = None
        self._fail_inflight("服务已停止")
        self._shutdown_browser()
        if self._stop.is_set():
            self.state = "stopped"

    def _boot_once(self) -> None:
        from camoufox.sync_api import Camoufox
        exe_path = self._exe if (self._exe and os.path.isfile(self._exe)) else None
        if not exe_path:
            self._log(
                "未找到本地内置浏览器 (%s)，将自动使用系统 Camoufox（首次运行会自动下载，如失败请手动执行: python -m camoufox fetch）"
                % self._exe
            )
        extra_kwargs: dict[str, Any] = {}
        if exe_path:
            extra_kwargs["executable_path"] = exe_path
        try:
            os.makedirs(self._user_data_dir, exist_ok=True)
        except OSError as exc:
            self._log("无法创建浏览器 Profile 目录 %s: %s（将退回临时 Profile）"
                      % (self._user_data_dir, exc))
            self._persistent = False
        else:
            self._persistent = True
        self._log("正在启动 Camoufox 浏览器 (无头=%s, 动态并发上限=%d页/平时保活1页, 持久化 Profile=%s)"
                  % (self._headless, self._page_count,
                     self._user_data_dir if self._persistent else "关闭"))
        self._slots.clear()
        self._inflight.clear()
        self._query_template = None
        self._next_grow_at = 0.0
        mem_prefs = dict(CAMOUFOX_MEMORY_PREFS)
        if self._persistent:
            driver = None
            try:
                driver = Camoufox(
                    persistent_context=True,
                    user_data_dir=self._user_data_dir,
                    headless=self._headless,
                    geoip=False,
                    humanize=True,
                    locale="zh-CN",
                    firefox_user_prefs=mem_prefs,
                    **extra_kwargs,
                )
                # persistent_context=True: __enter__ yields a BrowserContext, not
                # a Browser. Tabs come from the context and share its profile.
                self._context = driver.__enter__()
                self._playwright = driver
            except Exception as exc:
                # Never swallow silently: say what broke, then fall back.
                self._log("持久化 Profile 启动失败 (%s: %s)，改用临时 Profile"
                          % (type(exc).__name__, exc))
                try:
                    if driver is not None:
                        driver.__exit__(None, None, None)
                except Exception:
                    pass
                self._context = None
                self._playwright = None
                self._persistent = False
        if not self._persistent:
            self._playwright = Camoufox(headless=self._headless,
                                        geoip=False,
                                        humanize=True, locale="zh-CN",
                                        firefox_user_prefs=mem_prefs,
                                        **extra_kwargs)
            self._browser = self._playwright.__enter__()
            self._context = self._browser.new_context()
        else:
            self._browser = self._context
        if self._context is not None:
            # Cookies live in the persistent profile already; seeding once per
            # boot keeps a refreshed session.json effective without per-tab cost.
            try:
                self._seed_cookies(self._context)
            except Exception as exc:
                self._log("注入 Cookie 失败（继续使用 Profile 内已有登录态）: %s" % exc)
        self._log("浏览器内核已就绪，正在打开第 1 个标签页")
        first = self._open_slot(0)
        self._slots.append(first)
        self.state = "ready"
        self.ready_at = time.time()
        self.last_error = None
        self._ready.set()
        self._log("工作服务已就绪（当前 %d/%d 个标签页，设备身份=%s）"
                  % (len(self._slots), self._page_count,
                     "已获取" if self._query_template else "待获取"))

    def _fail_inflight(self, message: str) -> None:
        for task in list(self._inflight):
            task["error"] = message
            done = task.get("_done")
            if done is not None:
                done.set()
        self._inflight.clear()

    def _shutdown_browser(self) -> None:
        self._slots.clear()
        try:
            if self._playwright:
                self._playwright.__exit__(None, None, None)
        except Exception:
            pass
        self._playwright = None
        self._browser = None
        self._context = None

    def _open_slot(self, index: int) -> WorkerPage:
        """Prepare one more tab inside the shared persistent context."""
        ctx = self._context
        if ctx is None:
            raise DoubaoError("浏览器上下文未就绪，无法打开标签页")
        page = None
        if index == 0:
            bound = {id(s.page) for s in self._slots}
            try:
                for candidate in list(ctx.pages):
                    if id(candidate) in bound:
                        continue
                    try:
                        if candidate.is_closed():
                            continue
                    except Exception:
                        continue
                    page = candidate
                    self._log("复用持久化 Profile 中已存在的标签页")
                    break
            except Exception as exc:
                self._log("检测现成标签页失败，改为新建: %s" % exc)
        if page is None:
            page = ctx.new_page()
        slot = WorkerPage(index, page)
        # All tabs share one context now; keep the attribute for compatibility.
        slot.context = ctx
        self._install_recorder(slot)
        page.goto(DOUBAO_HOME, wait_until="domcontentloaded", timeout=120000)
        self._wait_for_composer(slot)
        self._dismiss_overlays(slot)
        return slot

    def _wait_for_composer(self, slot: WorkerPage, timeout_s: float = 15.0) -> None:
        """Wait for the composer instead of a fixed sleep, then settle briefly."""
        started = time.time()
        found = False
        while True:
            try:
                found = bool(slot.page.evaluate("""() => {
                  const el = document.querySelector('textarea') ||
                             document.querySelector('[contenteditable="true"]');
                  return !!el;
                }"""))
            except Exception:
                found = False
            if found:
                break
            if time.time() - started >= timeout_s:
                self._log("标签页 %d 在 %.0fs 内未检测到输入框，继续执行"
                          % (slot.index + 1, timeout_s))
                return
            try:
                slot.page.wait_for_timeout(250)
            except Exception:
                time.sleep(0.25)
        # Wait briefly for full load so Doubao's async toolbar pills (对话/项目)
        # finish inserting before UI clicks measure button coordinates.
        load_deadline = time.time() + 3.5
        while time.time() < load_deadline:
            try:
                if slot.page.evaluate("() => document.readyState === 'complete'"):
                    break
            except Exception:
                break
            try:
                slot.page.wait_for_timeout(200)
            except Exception:
                time.sleep(0.2)
        slot.page.wait_for_timeout(random.randint(350, 600))

    def _seed_cookies(self, ctx) -> None:
        if ctx is None:
            return
        new_cookies = self._session.get("host_cookies") or []
        new_sid = str((self._session.get("cookies") or {}).get("sessionid") or "").strip()
        if new_sid:
            try:
                existing = ctx.cookies(["https://www.doubao.com"])
                old_sid = next((c.get("value") for c in existing if c.get("name") == "sessionid"), "")
                if old_sid and old_sid != new_sid:
                    try:
                        ctx.clear_cookies(domain="doubao.com")
                    except TypeError:
                        ctx.clear_cookies()
                    self._log("检测到登录账号变化，已清理持久化 Profile 中的旧账号 Cookie")
            except Exception:
                pass
        payload = []
        for cookie in new_cookies:
            host = str(cookie.get("host") or ".doubao.com").strip()
            name = str(cookie.get("name") or "").strip()
            if not name:
                continue
            payload.append({
                "name": name,
                "value": str(cookie.get("value") or ""),
                "domain": host if host.startswith(".") else "." + host,
                "path": cookie.get("path") or "/",
                "secure": bool(cookie.get("secure", True)),
                "httpOnly": bool(cookie.get("httpOnly", False)),
                "sameSite": "Lax",
            })
        if not payload:
            return
        injected = 0
        try:
            ctx.add_cookies(payload)
            injected = len(payload)
        except Exception as batch_exc:
            for item in payload:
                try:
                    ctx.add_cookies([item])
                    injected += 1
                except Exception:
                    pass
            self._log("批量注入 Cookie 部分异常 (%s)，已逐条成功注入 %d/%d 条"
                      % (batch_exc, injected, len(payload)))
            return
        self._log("已注入 %d 条 Cookie" % injected)

    def _dismiss_overlays(self, slot: WorkerPage | None = None) -> None:
        target = (slot or self._slots[0]).page if self._slots else None
        if target is None:
            return
        try:
            target.evaluate("""() => {
              document.querySelectorAll('[role="dialog"],[data-radix-portal]').forEach(el => {
                if (el.parentElement) el.parentElement.removeChild(el);
              });
            }""")
        except Exception:
            pass

    _PASSIVE_QUERY_KEYS = {
        "aid", "device_id", "device_platform", "doubao_device_platform",
        "doubao_pc_version", "fp", "language", "os", "pc_version",
        "pkg_type", "real_aid", "region", "samantha_web", "sys_region",
        "tea_uuid", "tz_name", "use-olympus-account", "version_code",
        "web_id", "web_platform", "web_tab_id",
    }

    def _get_fp_cookie(self, ctx=None) -> str:
        """ByteDance's completion query `fp` equals the `s_v_web_id` cookie."""
        fp = str((self._session.get("cookies") or {}).get("s_v_web_id") or "").strip()
        if not fp and ctx is not None:
            try:
                for c in ctx.cookies(["https://www.doubao.com"]):
                    if c.get("name") == "s_v_web_id" and c.get("value"):
                        fp = str(c["value"]).strip()
                        break
            except Exception:
                pass
        return fp

    def _install_recorder(self, slot: WorkerPage) -> None:
        """Record the query string & bot_id of the page's own completion request."""

        def on_request(req):
            url = req.url or ""
            is_completion = "/chat/completion" in url and bool(req.post_data)
            if not is_completion:
                # Passively harvest core device identity from Doubao's boot API
                # requests (which carry device_id/web_id/tea_uuid/version_code)
                # combined with the s_v_web_id cookie (= fp), so cold starts do
                # not need a synthetic warmup turn.
                if (not slot.query_template or slot.query_template_passive) and "www.doubao.com/" in url:
                    sp = urlsplit(url)
                    if "device_id=" in sp.query and "version_code=" in sp.query:
                        raw_params = {k: v[0] for k, v in parse_qs(sp.query).items()}
                        fp_val = raw_params.get("fp") or self._get_fp_cookie(slot.context)
                        if raw_params.get("device_id") and raw_params.get("version_code") and fp_val:
                            filtered = {
                                k: v for k, v in raw_params.items()
                                if k in self._PASSIVE_QUERY_KEYS and v
                            }
                            filtered["fp"] = fp_val
                            filtered.setdefault("aid", raw_params.get("aid") or "497858")
                            filtered.setdefault("samantha_web", "1")
                            filtered.setdefault("use-olympus-account", "1")
                            filtered.setdefault("tz_name", "Asia/Shanghai")
                            slot.query_template = filtered
                            slot.query_template_passive = True
                            if filtered.get("web_tab_id"):
                                slot.web_tab_id = filtered["web_tab_id"]
                            if self._query_template is None or self._query_template_passive:
                                self._query_template = filtered
                                self._query_template_passive = True
                return
            sp = urlsplit(url)
            params = {k: v[0] for k, v in parse_qs(sp.query).items() if k != "a_bogus"}
            if "device_id" in params and "fp" in params:
                slot.query_template = params
                slot.query_template_passive = False
                if params.get("web_tab_id"):
                    slot.web_tab_id = params["web_tab_id"]
                self._query_template = params
                self._query_template_passive = False
            bid = _bot_id_from_body(req.post_data)
            if bid:
                slot.bot_id = bid
                self._bot_id = bid

        def on_response(resp):
            if "/chat/completion" not in resp.url:
                return
            if not slot.pending_prompt:
                return
            try:
                raw = resp.request.post_data or ""
            except Exception:
                raw = ""
            wanted = _norm_prompt(slot.pending_prompt or "")
            if wanted and raw:
                got = _norm_prompt(_text_from_body(raw))
                if got and wanted not in got and got not in wanted:
                    # Keep unmatched POST completion responses on this exclusive busy tab
                    # as a fallback in case the editor normalized punctuation or whitespace.
                    if resp.request.method == "POST":
                        slot.fallback_responses.append(resp)
                    return
            slot.responses.append(resp)

        def on_request_done(req):
            if "/chat/completion" in (req.url or ""):
                slot.finished_req_ids.add(id(req))

        def on_route(route):
            req = route.request
            guard = slot.ui_guard
            if guard is None or req.method != "POST":
                route.continue_()
                return
            slot.ui_guard = None
            got = _image_ability_from_body(req.post_data or "")
            want_model = guard.get("model") or ""
            want_ratio = guard.get("ratio") or ""
            bad = None
            if got is None:
                bad = "请求体里没有 chat_ability（页面没有进入图片生成模式）"
            elif got[0] != want_model:
                bad = "chat_ability.model=%r，期望 %r" % (got[0], want_model)
            elif want_ratio and got[1] != want_ratio:
                bad = "chat_ability.ratio=%r，期望 %r" % (got[1], want_ratio)
            if bad:
                slot.ui_guard_violation = bad
                self._log("标签页 %d 拦截了不符合预期的生图请求：%s" % (slot.index + 1, bad))
                try:
                    route.abort()
                except Exception:
                    pass
                return
            slot.ui_guard_seen = got
            route.continue_()

        slot.page.on("request", on_request)
        slot.page.on("response", on_response)
        slot.page.on("requestfinished", on_request_done)
        slot.page.on("requestfailed", on_request_done)
        try:
            slot.page.route("**/chat/completion**", on_route)
        except Exception as exc:
            self._log("标签页 %d 安装生图请求校验失败: %s" % (slot.index + 1, exc))

    def _warmup(self, slot: WorkerPage | None = None) -> None:
        """Run one quick UI turn so the tab mints its live device identity."""
        target = slot or (self._slots[0] if self._slots else None)
        if target is None:
            return
        try:
            target.page.evaluate("""() => {
              const el = document.querySelector('textarea') ||
                         document.querySelector('[contenteditable="true"]');
              if (el) el.focus();
            }""")
            target.page.keyboard.type("你好", delay=25)
            target.page.wait_for_timeout(600)
            target.page.keyboard.press("Enter")
            # Mark turns >= 1 so any later UI turn starts a fresh conversation
            # instead of appending onto the warmup thread.
            target.turns = max(1, target.turns + 1)
        except Exception as exc:
            self._log("标签页 %d 预热发送失败: %s" % (target.index + 1, exc))
            return
        for _ in range(18):
            if target.query_template:
                self._log("标签页 %d 设备身份已捕获 (device_id=%s)"
                          % (target.index + 1,
                             str(target.query_template.get("device_id", ""))[:8] + "…"))
                return
            target.page.wait_for_timeout(1000)
        self._log("标签页 %d 预热未捕获到设备身份，后续按需自动回退或重试" % (target.index + 1))

    # -- main dispatch loop ------------------------------------------------

    def _page_is_closed(self, slot: WorkerPage) -> bool:
        try:
            return bool(slot.page.is_closed())
        except Exception:
            return True

    def _recover_dead_slot(self, slot: WorkerPage, exc: BaseException) -> None:
        """Recover a closed primary tab in place, or drop an extra on-demand tab."""
        idx = slot.index
        if slot in self._slots:
            self._slots.remove(slot)
        if self._context is None:
            raise exc
        if idx > 0 and self._slots:
            self._log(
                "检测到副标签页 %d 已关闭或断开 (%s)，已从池中移除（下次并发时按需重建）"
                % (idx + 1, type(exc).__name__)
            )
            return
        self._log("检测到标签页 %d 已关闭或断开 (%s)，正在尝试重建…" % (idx + 1, type(exc).__name__))
        try:
            replacement = self._open_slot(idx)
            self._slots.append(replacement)
            self._slots.sort(key=lambda s: s.index)
            self._log("标签页 %d 重建完成" % (idx + 1))
        except Exception as reopen_exc:
            self._log("浏览器上下文已失效，触发自动重启恢复: %s" % reopen_exc)
            raise reopen_exc from exc

    def _close_extra_slot(self, slot: WorkerPage, idle_for: float) -> None:
        """Close an idle extra on-demand tab to reclaim browser memory."""
        if slot in self._slots:
            self._slots.remove(slot)
        try:
            if not slot.page.is_closed():
                slot.page.close()
        except Exception:
            pass
        self._log(
            "副标签页 %d 已空闲 %.0f 秒，已自动关闭回收内存（当前保活 %d/%d 页）"
            % (slot.index + 1, idle_for, len(self._slots), self._page_count)
        )

    def _has_live_queued_task(self) -> bool:
        """Drop cancelled tasks at queue head and report if a live task is waiting."""
        with self._queue_lock:
            while self._queue:
                cand_task, cand_done = self._queue[0]
                cancel_ev = cand_task.get("_cancel")
                if cancel_ev is not None and cancel_ev.is_set():
                    self._queue.pop(0)
                    cand_task["error"] = "请求已取消"
                    cand_done.set()
                    continue
                return True
        return False

    def _pick_idle_slot(self, idle: list[WorkerPage], task: dict) -> WorkerPage:
        """Choose the best idle tab using conversation & mode affinity."""
        work = bool(task.get("work"))
        target_kind = "work" if work else ("image" if task.get("image_model") else "chat")
        conv_key = (task.get("user") or "").strip()
        want_reuse = self.reuse_conversation and target_kind in ("work", "image") and not task.get("fresh_conversation")

        def score(s: WorkerPage) -> tuple[int, int, int, int]:
            # Lower tuple wins.
            exact_thread = 1
            if want_reuse:
                if (s.fetch_conv_id and s.fetch_thread_kind == target_kind and s.fetch_thread_key == conv_key) or (
                    s.thread_kind == target_kind and s.thread_key == conv_key
                ):
                    exact_thread = 0
            mode_match = 0 if (s.work_mode == work) else 1
            has_id = 0 if (s.query_template and not s.query_template_passive) else (1 if s.query_template else 2)
            return (exact_thread, mode_match, has_id, s.turns)

        return min(idle, key=score)

    def _loop(self) -> None:
        """Dispatch queued turns across tabs, interleaving polling phases."""
        while not self._stop.is_set():
            # Prune any idle tab whose underlying Playwright page died unexpectedly.
            for slot in list(self._slots):
                if not slot.busy and self._page_is_closed(slot):
                    self._recover_dead_slot(slot, RuntimeError("TargetClosedError: tab closed while idle"))

            # Reap idle extra tabs (index > 0) after EXTRA_TAB_IDLE_SECONDS so memory
            # drops back to 1 warm tab between bursts while keeping tab #1 instant.
            if len(self._slots) > 1 and not self._has_live_queued_task():
                now_ts = time.time()
                for extra in list(self._slots):
                    if len(self._slots) <= 1:
                        break
                    if extra.index == 0 or extra.busy:
                        continue
                    idle_for = now_ts - extra.last_used_at
                    if idle_for >= EXTRA_TAB_IDLE_SECONDS:
                        self._close_extra_slot(extra, idle_for)

            # Admit queued work onto idle tabs; open extra tabs strictly on demand
            # when all existing tabs are busy and concurrent requests are queued.
            while True:
                idle = [s for s in self._slots if not s.busy]
                if (
                    not idle
                    and len(self._slots) < self._page_count
                    and time.time() >= self._next_grow_at
                    and self._has_live_queued_task()
                ):
                    try:
                        existing_indices = {s.index for s in self._slots}
                        idx = next(
                            (i for i in range(self._page_count) if i not in existing_indices),
                            len(self._slots),
                        )
                        self._log("检测到并发排队，正在按需开启标签页 %d/%d…" % (idx + 1, self._page_count))
                        new_slot = self._open_slot(idx)
                        self._slots.append(new_slot)
                        self._slots.sort(key=lambda s: s.index)
                        idle = [s for s in self._slots if not s.busy]
                        self._log("按需标签页 %d 已就绪（当前 %d/%d 页）" % (idx + 1, len(self._slots), self._page_count))
                    except Exception as exc:
                        if _is_target_closed_error(exc):
                            raise
                        self._next_grow_at = time.time() + 10.0
                        self._log("按需扩展标签页失败（10秒后重试）: %s" % exc)
                        break
                if not idle:
                    break
                task = None
                done = None
                with self._queue_lock:
                    while self._queue and idle:
                        cand_task, cand_done = self._queue.pop(0)
                        cancel_ev = cand_task.get("_cancel")
                        if cancel_ev is not None and cancel_ev.is_set():
                            cand_task["error"] = "请求已取消"
                            cand_done.set()
                            continue
                        task, done = cand_task, cand_done
                        break
                if task is None:
                    break
                slot = self._pick_idle_slot(idle, task)
                slot.busy = True
                slot.active_task_id = task["id"]
                slot.active_model = ("work" if task.get("work")
                                     else (task.get("image_model") or "chat"))
                slot.active_started = time.time()
                try:
                    self._begin_turn(slot, task)
                    task["_slot"] = slot
                    task["_done"] = done
                    self._inflight.append(task)
                except DoubaoError as exc:
                    self._release_slot(slot)
                    task["error"] = str(exc)
                    task["error_code"] = exc.code
                    task["risk_control"] = exc.risk_control
                    task["error_transport"] = exc.transport
                    task["error_decision"] = exc.decision
                    done.set()
                except Exception as exc:  # noqa: BLE001
                    self._release_slot(slot)
                    task["error"] = "%s: %s" % (type(exc).__name__, exc)
                    done.set()
                    if _is_target_closed_error(exc):
                        self._recover_dead_slot(slot, exc)

            if not self._inflight:
                time.sleep(0.05)
                continue

            # Advance every in-flight turn one step.
            for task in list(self._inflight):
                slot = task["_slot"]
                fatal_exc: BaseException | None = None
                try:
                    finished = self._poll_turn(slot, task)
                except DoubaoError as exc:
                    finished = True
                    task["error"] = str(exc)
                    task["error_code"] = exc.code
                    task["risk_control"] = exc.risk_control
                    task["error_transport"] = exc.transport
                    task["error_decision"] = exc.decision
                except Exception as exc:  # noqa: BLE001
                    finished = True
                    task["error"] = "%s: %s" % (type(exc).__name__, exc)
                    if _is_target_closed_error(exc):
                        fatal_exc = exc
                if finished:
                    if task.get("error"):
                        if task.get("_mode") == "ui":
                            slot.reset_ui_thread()
                        elif task.get("_mode") == "fetch" and task.get("_reused_fetch"):
                            slot.reset_fetch_thread()
                    self._inflight.remove(task)
                    self._release_slot(slot)
                    task["_done"].set()
                    if fatal_exc is not None:
                        self._recover_dead_slot(slot, fatal_exc)
            time.sleep(0.18)

    @staticmethod
    def _release_slot(slot: WorkerPage) -> None:
        slot.busy = False
        slot.last_used_at = time.time()
        slot.pending_prompt = None
        slot.active_task_id = None
        slot.active_mode = None
        slot.active_model = None
        slot.active_started = None
        slot.ui_guard = None
        slot.ui_guard_violation = None
        slot.ui_guard_seen = None

    def _choose_mode(self, slot: WorkerPage, task: dict) -> str:
        """Choose 'fetch' or 'ui' for this turn."""
        if self.transport == "ui":
            return "ui"
        if self.transport == "fetch":
            return "fetch"
        # "auto": use UI for work mode (verified tab/effort choreography),
        # and in-page fetch for standard Seedream image & chat turns so model,
        # aspect ratio, fresh conversation, and live streaming all work.
        if task.get("work"):
            return "ui"
        # Recently tripped 710022004 on fetch: stay on UI instead of hammering
        # the guarded endpoint for another half hour.
        if time.time() < self._fetch_blocked_until:
            return "ui"
        if slot.query_template or self._query_template:
            return "fetch"
        return "ui"

    def _begin_turn(self, slot: WorkerPage, task: dict) -> None:
        mode = self._choose_mode(slot, task)
        task["_mode"] = mode
        slot.active_mode = mode
        if mode == "fetch":
            self._start_fetch_turn(slot, task)
        else:
            self._start_ui_turn(slot, task)

    def _poll_turn(self, slot: WorkerPage, task: dict) -> bool:
        if task.get("_mode") == "fetch":
            return self._poll_fetch_turn(slot, task)
        return self._poll_ui_turn(slot, task)

    # -- In-page fetch path (exact model/ratio + isolated conversation) ----

    def _start_fetch_turn(self, slot: WorkerPage, task: dict) -> None:
        query = slot.query_template or self._query_template
        if not query and self.transport == "fetch":
            # Explicit fetch-only mode has no UI turn to harvest the identity
            # from, so the warmup turn is the only way to mint one. It is never
            # sent on boot or on tab growth anymore.
            self._warmup(slot)
            query = slot.query_template or self._query_template
        if not query:
            if self.transport == "auto":
                self._log("未获取到设备身份，自动切换到网页输入模式")
                task["_mode"] = "ui"
                slot.active_mode = "ui"
                self._start_ui_turn(slot, task)
                return
            raise DoubaoError("页面尚未生成设备身份 (device_id/fp)，请刷新登录态或改用 auto 模式")

        bot_id = slot.bot_id or self._bot_id or DEFAULT_BOT_ID
        # Give each tab its own web_tab_id so parallel fetches do not collide
        # on the same tab fingerprint under shark_admin risk control.
        query_params = dict(query)
        if slot.web_tab_id:
            query_params["web_tab_id"] = slot.web_tab_id
        url = DOUBAO_COMPLETION_URL + "?" + urlencode(query_params)

        target_kind = "work" if task.get("work") else ("image" if task.get("image_model") else "chat")
        conv_key = (task.get("user") or "").strip()
        conv_id = task.get("conversation_id") or ""
        sec_id = task.get("section_id") or ""
        task["_reused_fetch"] = False
        if (
            self.reuse_conversation
            and target_kind in ("work", "image")
            and not conv_id
            and not task.get("fresh_conversation")
        ):
            same_bucket = (
                slot.fetch_thread_kind == target_kind
                and slot.fetch_thread_key == conv_key
            )
            within_limit = (
                self.reuse_max_turns == 0
                or slot.fetch_thread_turns < self.reuse_max_turns
            )
            if slot.fetch_conv_id and same_bucket and within_limit:
                conv_id = slot.fetch_conv_id
                sec_id = slot.fetch_section_id
                task["_reused_fetch"] = True
            else:
                slot.reset_fetch_thread()

        if task.get("work"):
            effort = task.get("reasoning_effort") or WORK_REASONING_EFFORT
            msg_text = self._prepare_image_prompt(
                task["prompt"],
                ratio=task.get("ratio") or "auto",
                forced=bool(task.get("ratio_forced")),
                single_image=(task.get("n", 1) <= 1),
                work=True,
                ui_mode=False,
                inject_guard=self.inject_single_image_guard,
                preserve_newlines=True,
            )
            body = slot.page.evaluate(BUILD_WORK_BODY_JS, {
                "conversationId": conv_id,
                "sectionId": sec_id,
                "botId": bot_id,
                "modelKey": WORK_MODEL,
                "reasoningEffort": int(effort),
                "messageText": msg_text,
            })
        elif task.get("image_model"):
            img_prompt = self._prepare_image_prompt(
                task["prompt"],
                ratio=task.get("ratio") or "auto",
                forced=bool(task.get("ratio_forced")),
                single_image=(task.get("n", 1) <= 1),
                work=False,
                ui_mode=False,
                inject_guard=self.inject_single_image_guard,
                preserve_newlines=True,
            )
            body = slot.page.evaluate(BUILD_IMAGE_BODY_JS, {
                "prompt": img_prompt,
                "model": task["image_model"],
                "ratio": task.get("ratio") or "auto",
                "conversationId": conv_id,
                "sectionId": sec_id,
                "botId": bot_id,
            })
        else:
            body = slot.page.evaluate(BUILD_BODY_JS, {
                "prompt": task["prompt"],
                "conversationId": conv_id,
                "sectionId": sec_id,
                "botId": bot_id,
                "modelItemKey": task.get("model_item_key") or "0",
            })

        req_id = "req_" + uuid.uuid4().hex[:12]
        timeout_ms = int((task["timeout"] + GRACE_SECONDS) * 1000)
        slot.page.evaluate(START_FETCH_JS, {
            "url": url,
            "body": body,
            "timeoutMs": timeout_ms,
            "reqId": req_id,
        })
        slot.turns += 1
        task["_req_id"] = req_id
        task["_offset"] = 0
        task["_sse_buf"] = ""
        task["_sse_scan_pos"] = 0
        task["_saw_chunk_delta"] = False
        task["_emitted_text"] = ""
        task["_started"] = time.time()

    def _emit_events_delta(self, task: dict, events: list[dict]) -> None:
        cb = task.get("on_delta")
        if cb is None:
            return
        for ev in events:
            blocks, deltas, _ = _event_text_pieces(ev)
            if deltas:
                task["_saw_chunk_delta"] = True
                for piece in deltas:
                    if not piece:
                        continue
                    task["_emitted_text"] = task.get("_emitted_text", "") + piece
                    try:
                        cb(piece)
                    except Exception:
                        pass
            elif blocks and not task.get("_saw_chunk_delta"):
                prev = task.get("_emitted_text", "")
                merged = _merge_block_pieces(([prev] if prev else []) + blocks)
                if len(merged) > len(prev) and merged.startswith(prev):
                    new_part = merged[len(prev):]
                    task["_emitted_text"] = merged
                    if new_part:
                        try:
                            cb(new_part)
                        except Exception:
                            pass

    def _emit_stream_deltas(self, task: dict) -> None:
        if task.get("on_delta") is None:
            return
        buf = task["_sse_buf"]
        pos = task.get("_sse_scan_pos", 0)
        last_sep = buf.rfind("\n\n", pos)
        if last_sep < 0:
            return
        chunk = buf[pos:last_sep]
        task["_sse_scan_pos"] = last_sep + 2
        self._emit_events_delta(task, parse_sse(chunk))

    def _abort_inpage_fetch(self, slot: WorkerPage, req_id: str, reason: str) -> None:
        try:
            slot.page.evaluate(ABORT_FETCH_JS, {"reqId": req_id, "reason": reason})
        except Exception:
            pass

    def _poll_fetch_turn(self, slot: WorkerPage, task: dict) -> bool:
        cancel_ev = task.get("_cancel")
        if cancel_ev is not None and cancel_ev.is_set():
            self._abort_inpage_fetch(slot, task.get("_req_id") or "", "cancelled")
            raise DoubaoError("客户端已取消请求", transport="fetch")

        state = slot.page.evaluate(POLL_FETCH_JS, {
            "reqId": task["_req_id"],
            "offset": task["_offset"],
        })
        if state.get("delta"):
            task["_sse_buf"] += state["delta"].replace("\r\n", "\n")
            task["_offset"] = state["offset"]
            self._emit_stream_deltas(task)

        if not state.get("done"):
            if time.time() > task["_started"] + task["timeout"] + GRACE_SECONDS:
                self._abort_inpage_fetch(slot, task.get("_req_id") or "", "timeout")
                raise DoubaoError(
                    "TIMEOUT_MAY_HAVE_IMAGE: 页面内请求超时 (%.0fs)。" % task["timeout"],
                    transport="fetch",
                )
            return False

        # Flush any trailing SSE event on completion.
        if task.get("on_delta") and task["_sse_scan_pos"] < len(task["_sse_buf"]):
            tail = task["_sse_buf"][task["_sse_scan_pos"]:]
            task["_sse_scan_pos"] = len(task["_sse_buf"])
            self._emit_events_delta(task, parse_sse(tail))

        raw = task["_sse_buf"]
        if state.get("error") and not raw.strip():
            if self._can_fallback_to_ui(task):
                self._fallback_to_ui(slot, task, state["error"])
                return False
            raise DoubaoError("页面内请求失败: %s" % state["error"], transport="fetch")

        events = parse_sse(raw)
        err = find_error(events)
        if err:
            risk = _is_risk_error(err)
            err_text = _format_upstream_error(err)
            # Risk control on the guarded endpoint: stop using fetch for a while
            # and let the official front end send the request instead.
            if err.get("code") == 710022004 and self._can_fallback_to_ui(task):
                self._fetch_blocked_until = time.time() + FETCH_RISK_BYPASS_SECONDS
                self._log(
                    "fetch 通道触发 710022004（%s）：已自动切换为网页输入模式重试，"
                    "并在 %.0f 分钟内优先走 UI 以避免反复撞风控"
                    % (err_text, FETCH_RISK_BYPASS_SECONDS / 60.0))
                self._fallback_to_ui(slot, task, err_text)
                return False
            # Parameter mismatch (e.g. 710020202) in auto mode can safely retry via UI.
            if not risk and err.get("code") == 710020202 and self._can_fallback_to_ui(task):
                self._fallback_to_ui(slot, task, err_text)
                return False
            raise DoubaoError(err_text, code=err["code"], risk_control=risk,
                              transport="fetch", decision=err.get("decision"))

        images = extract_images(events)
        reply = extract_text(events)
        target_kind = "work" if task.get("work") else ("image" if task.get("image_model") else "chat")
        conv_key = (task.get("user") or "").strip()
        if target_kind in ("work", "image"):
            if not images:
                # Never keep reusing a conversation where Doubao refused to draw,
                # got confused by prior context, or hit a transient glitch.
                slot.reset_fetch_thread()
            elif self.reuse_conversation:
                cid, sid = extract_conv_meta(events)
                if cid:
                    slot.fetch_conv_id = cid
                    if sid:
                        slot.fetch_section_id = sid
                    slot.fetch_thread_kind = target_kind
                    slot.fetch_thread_key = conv_key
                    slot.fetch_thread_turns = (slot.fetch_thread_turns + 1) if task.get("_reused_fetch") else 1
        task["result"] = {
            "events": events,
            "images": images,
            "text": reply,
            "raw_length": len(raw),
            "transport": "fetch",
            "reused_conversation": bool(task.get("_reused_fetch")),
        }
        return True

    def _can_fallback_to_ui(self, task: dict) -> bool:
        return (self.transport == "auto" and not task.get("_retried_ui")
                and not task.get("_emitted_text"))

    def _fallback_to_ui(self, slot: WorkerPage, task: dict, reason: str) -> None:
        self._log("fetch 通道异常 (%s)，自动切换为网页输入重试" % reason)
        task["_retried_ui"] = True
        task["_mode"] = "ui"
        slot.active_mode = "ui"
        self._start_ui_turn(slot, task)

    @staticmethod
    def _has_cjk(text: str) -> bool:
        return bool(re.search(r"[\u4e00-\u9fff]", text or ""))

    @staticmethod
    def _ratio_note(ratio: str, forced: bool = False, prompt: str = "", english: bool = False) -> str:
        if not ratio or ratio == "auto":
            return ""
        if not forced and ratio in prompt:
            return ""
        if english:
            if forced:
                return "Aspect ratio override: strictly %s" % ratio
            return "Aspect ratio: %s" % ratio
        if ratio in {"3:4", "2:3", "9:16", "9:21"}:
            orient = "竖版构图"
        elif ratio in {"4:3", "3:2", "16:9", "21:9"}:
            orient = "横版构图"
        elif ratio == "1:1":
            orient = "方形构图"
        else:
            orient = "%s比例构图" % ratio
        if forced:
            return "画面比例覆盖要求：必须按 %s %s生成" % (
                ratio, orient
            )
        return "画面比例：%s，%s" % (ratio, orient)

    @staticmethod
    def _prepare_image_prompt(prompt: str, *, ratio: str = "auto",
                              forced: bool = False, single_image: bool = True,
                              work: bool = False, ui_mode: bool = False,
                              inject_guard: bool = True,
                              preserve_newlines: bool = False) -> str:
        """Prepare image prompts while optionally preserving line structure and language."""
        raw = (prompt or "").replace("\r\n", "\n").replace("\r", "\n").strip()
        if preserve_newlines:
            lines = [" ".join(line.split()) for line in raw.split("\n")]
            text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
        else:
            text = " ".join(raw.split())

        english = bool(text) and not DoubaoWorker._has_cjk(text)
        notes: list[str] = []
        if inject_guard and single_image:
            has_single_guard = bool(
                re.search(r"(?:Generate\s+ONE\s+single\b|只生成1张|只输出1张)", text, re.I)
            )
            if english:
                if has_single_guard:
                    if work:
                        notes.append("call the image tool once only, no multiple separate images or variants")
                    else:
                        notes.append("no multiple separate images or variants")
                elif work:
                    notes.append("call the image tool once only, output strictly ONE single complete image, no variants")
                else:
                    notes.append("output strictly ONE single complete image, no multiple images or variants")
            elif has_single_guard:
                if work:
                    notes.append("仅调用1次生图工具，禁止输出多张独立图片或并列变体")
                else:
                    notes.append("禁止输出多张独立图片或并列变体")
            elif work:
                notes.append("仅调用1次生图工具、严格只输出1张完整成图，禁止输出多张独立图片、候选图或并列变体")
            else:
                notes.append("严格只输出1张完整成图，禁止输出多张独立图片、候选图或并列变体")
        if inject_guard or forced:
            ratio_note = DoubaoWorker._ratio_note(ratio, forced=forced, prompt=text, english=english)
            if ratio_note:
                notes.append(ratio_note)
        if notes:
            guard = ("(%s)" % "; ".join(notes)) if english else ("（%s）" % "；".join(notes))
            avoid = re.search(r"(?<![0-9A-Za-z_])Avoid:\s*", text)
            if avoid:
                head = text[:avoid.start()].rstrip()
                tail = text[avoid.start():].lstrip()
                sep = "\n" if (preserve_newlines and "\n" in text) else " "
                text = sep.join(part for part in (head, guard, tail) if part)
            else:
                sep = "\n" if (preserve_newlines and "\n" in text) else " "
                text = "%s%s%s" % (text, sep, guard)

        if ui_mode and not work:
            if single_image and inject_guard:
                if text.startswith(("生成图片：", "生成图片:")):
                    text = IMAGE_PROMPT_PREFIX + text[5:].lstrip()
                elif not text.startswith(_ZH_SINGLE_IMAGE_PREFIXES):
                    text = IMAGE_PROMPT_PREFIX + text
            elif _needs_image_prefix(text):
                text = IMAGE_PROMPT_PREFIX + text
        return text

    # -- UI-driven path (work mode & fallback, always isolated thread) -----

    def _pick_work_tab(self, slot: WorkerPage) -> None:
        """Switch the composer to 工作模式, verifying it actually took effect."""
        if self._work_tab_active(slot):
            slot.work_mode = True
            return

        if not self._has_mode_switch(slot):
            self._goto_new_chat(slot)

        box = slot.page.evaluate("""() => {
          const els = Array.from(document.querySelectorAll('*')).filter(el => {
            const t = (el.textContent || '').trim();
            return t === '工作' && el.children.length <= 2;
          });
          if (!els.length) return null;
          const r = els[els.length - 1].getBoundingClientRect();
          if (!r.width) return null;
          return {x: r.x + r.width / 2, y: r.y + r.height / 2};
        }""")
        if not box:
            raise DoubaoError("未找到“工作”标签，已拒绝发送（避免误扣每日免费生图额度）")

        slot.page.mouse.click(box["x"], box["y"])
        slot.page.wait_for_timeout(4500)

        if not self._work_tab_active(slot):
            raise DoubaoError("无法确认“工作模式”已激活，已拒绝发送")
        slot.work_mode = True

    def _has_mode_switch(self, slot: WorkerPage) -> bool:
        try:
            return bool(slot.page.evaluate("""() => {
              let found = false;
              document.querySelectorAll('*').forEach(el => {
                if (found || el.children.length > 2) return;
                if ((el.textContent || '').trim() === '工作') {
                  const r = el.getBoundingClientRect();
                  if (r.width > 0) found = true;
                }
              });
              return found;
            }"""))
        except Exception:
            return False

    def _goto_new_chat(self, slot: WorkerPage) -> None:
        try:
            slot.page.goto(DOUBAO_HOME, wait_until="domcontentloaded", timeout=90000)
        except Exception:
            slot.page.evaluate("() => { location.href = '/chat/'; }")
        self._wait_for_composer(slot)
        self._dismiss_overlays(slot)
        slot.page.wait_for_timeout(800)
        slot.seen_image_keys.clear()

    def _click_exact_button(self, slot: WorkerPage, labels: list[str],
                            max_children: int = 2) -> bool:
        try:
            box = slot.page.evaluate("""({labels, maxChildren}) => {
              const wanted = new Set(labels);
              const matches = [];
              for (const el of document.querySelectorAll('*')) {
                if (el.children.length > maxChildren) continue;
                const t = (el.textContent || '').trim();
                if (!wanted.has(t)) continue;
                const r = el.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) continue;
                matches.push({x: r.x + r.width / 2, y: r.y + r.height / 2});
              }
              return matches.length ? matches[matches.length - 1] : null;
            }""", {"labels": labels, "maxChildren": max_children})
        except Exception:
            box = None
        if not box:
            return False
        try:
            slot.page.mouse.click(box["x"], box["y"])
            return True
        except Exception:
            return False

    def _ensure_chat_tab(self, slot: WorkerPage) -> None:
        """Guarantee the tab is on normal chat mode (never Work mode) for free requests."""
        if not self._work_tab_active(slot):
            slot.work_mode = False
            return

        self._log("标签页 %d 检测到处于工作模式，正在切回普通对话模式（防止免费生图误扣积分）"
                  % (slot.index + 1))
        if self._click_exact_button(slot, ["对话", "新对话"], max_children=3):
            slot.page.wait_for_timeout(2500)
            self._dismiss_overlays(slot)
        if self._work_tab_active(slot):
            self._goto_new_chat(slot)
        if self._work_tab_active(slot):
            if self._click_exact_button(slot, ["对话"], max_children=2):
                slot.page.wait_for_timeout(2500)
                self._dismiss_overlays(slot)
        if self._work_tab_active(slot):
            raise DoubaoError("无法退出豆包“工作模式”，已拒绝发送（避免免费渠道误扣积分）")
        slot.work_mode = False

    def _start_new_thread(self, slot: WorkerPage, *, work: bool = False) -> None:
        """Start a fresh conversation in the requested surface (chat vs work)."""
        wanted = ["新工作任务"] if work else ["新对话"]
        clicked = False
        try:
            clicked = bool(slot.page.evaluate("""(wanted) => {
              for (const el of document.querySelectorAll('*')) {
                if (el.children.length > 3) continue;
                const t = (el.textContent || '').trim();
                if (!wanted.includes(t)) continue;
                const r = el.getBoundingClientRect();
                if (!r.width || !r.height) continue;
                el.click();
                return true;
              }
              return false;
            }""", wanted))
        except Exception:
            clicked = False

        if clicked:
            slot.page.wait_for_timeout(2400)
            self._dismiss_overlays(slot)
            slot.page.wait_for_timeout(500)
        else:
            self._goto_new_chat(slot)
        slot.work_mode = self._work_tab_active(slot)
        slot.thread_turns = 0
        slot.thread_kind = None
        slot.seen_image_keys.clear()

    def _work_tab_active(self, slot: WorkerPage) -> bool:
        try:
            return bool(slot.page.evaluate("""() => {
              for (const el of document.querySelectorAll('*')) {
                if (el.children.length > 3) continue;
                const t = (el.textContent || '').trim();
                if (!t || t.length > 48) continue;
                if (!/^(?:DeepSeek|GLM|Kimi|Qwen)(?:[\\s\\-V0-9.]|$)/.test(t)) continue;
                const r = el.getBoundingClientRect();
                if (r.width > 0 && r.height > 0 && r.height <= 64) return true;
              }
              return false;
            }"""))
        except Exception:
            return False

    def _set_effort(self, slot: WorkerPage, level: str) -> None:
        label = {"low": "低", "medium": "中", "high": "高", "extra_high": "极高", "max": "最高"}.get(level)
        if not label:
            return
        try:
            chip = slot.page.evaluate("""() => {
              const els = Array.from(document.querySelectorAll('*')).filter(el => {
                const t = (el.textContent || '').trim();
                return /^DeepSeek V4/.test(t) && el.children.length <= 3;
              });
              if (!els.length) return null;
              const r = els[els.length - 1].getBoundingClientRect();
              if (!r.width) return null;
              return {x: r.x + r.width / 2, y: r.y + r.height / 2};
            }""")
            if not chip:
                return
            slot.page.mouse.click(chip["x"], chip["y"])
            slot.page.wait_for_timeout(2200)

            row = slot.page.evaluate("""() => {
              const els = Array.from(document.querySelectorAll('*')).filter(el => {
                const t = (el.textContent || '').trim();
                return /推理强度/.test(t) && t.length < 30 && el.children.length <= 4;
              });
              if (!els.length) return null;
              const r = els[els.length - 1].getBoundingClientRect();
              return {x: r.x + r.width / 2, y: r.y + r.height / 2};
            }""")
            if row:
                slot.page.mouse.move(row["x"], row["y"])
                slot.page.wait_for_timeout(1200)

            opt = slot.page.evaluate("""(lv) => {
              const els = Array.from(document.querySelectorAll('*')).filter(el => {
                const t = (el.textContent || '').trim();
                return t === lv && el.children.length <= 2;
              });
              const vis = els.map(el => el.getBoundingClientRect()).filter(r => r.width > 0);
              if (!vis.length) return null;
              const r = vis[vis.length - 1];
              return {x: r.x + r.width / 2, y: r.y + r.height / 2};
            }""", label)
            if opt:
                slot.page.mouse.click(opt["x"], opt["y"])
                slot.page.wait_for_timeout(1500)
            slot.page.keyboard.press("Escape")
            slot.page.wait_for_timeout(800)
        except Exception as exc:
            self._log("切换推理强度失败（继续执行）: %s" % exc)

    # -- 图片生成 composer (model + ratio pinned exactly like a manual pick) --

    _IMAGE_LABELS_JS = r"""() => {
      const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
      const inPopup = el => !!el.closest('[role="menu"],[role="dialog"],[role="listbox"],[data-radix-popper-content-wrapper]');
      const isOpen = el => !!el && (el.getAttribute('aria-expanded') === 'true' || el.getAttribute('data-state') === 'open');
      let model = null, ratio = null;
      const mBtn = document.querySelector('button[data-input-engine-actionbar-control-key="model"]');
      if (mBtn && vis(mBtn)) {
        const t = (mBtn.textContent || '').trim().replace(/\s+/g, ' ');
        const r = mBtn.getBoundingClientRect();
        const name = t.startsWith('模型 ') ? t.slice(3).trim() : t;
        model = {text: name, x: r.x + r.width / 2, y: r.y + r.height / 2, open: isOpen(mBtn)};
      }
      const rBtn = document.querySelector('button[data-input-engine-actionbar-render-entry-key="image-generation-params-panel"]');
      if (rBtn && vis(rBtn)) {
        const t = (rBtn.textContent || '').trim().replace(/\s+/g, ' ');
        const r = rBtn.getBoundingClientRect();
        ratio = {text: t, x: r.x + r.width / 2, y: r.y + r.height / 2, open: isOpen(rBtn)};
      }
      if (!model || !ratio) {
        const ratios = [];
        for (const el of document.querySelectorAll('div,span,button')) {
          if (el.children.length > 3 || !vis(el) || inPopup(el)) continue;
          const t = (el.textContent || '').trim().replace(/\s+/g, ' ');
          const r = el.getBoundingClientRect();
          if (!model && /^模型 \S.{0,40}$/.test(t)) {
            const btn = el.closest('button');
            model = {text: t.slice(3).trim(), x: r.x + r.width / 2, y: r.y + r.height / 2, open: isOpen(btn)};
          } else if (!ratio && /^(自动比例|\d+:\d+)( · (保留背景|透明背景))?$/.test(t)) {
            const btn = el.closest('button');
            ratios.push({text: t, x: r.x + r.width / 2, y: r.y + r.height / 2, open: isOpen(btn)});
          }
        }
        if (!ratio && model) {
          const row = ratios.filter(c => Math.abs(c.y - model.y) < 20 && c.x > model.x);
          if (row.length) ratio = row[row.length - 1];
        }
      }
      return {model, ratio};
    }"""

    def _image_labels(self, slot: WorkerPage) -> dict:
        try:
            return slot.page.evaluate(self._IMAGE_LABELS_JS) or {}
        except Exception:
            return {}

    def _click_menu_option(self, slot: WorkerPage, selector: str, label: str) -> bool:
        try:
            box = slot.page.evaluate("""({selector, label}) => {
              const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
              const hits = [];
              for (const el of document.querySelectorAll(selector)) {
                if (!vis(el)) continue;
                const own = (el.textContent || '').trim();
                let ok = own === label;
                if (!ok) {
                  for (const d of el.querySelectorAll('div,span')) {
                    if ((d.textContent || '').trim() === label) { ok = true; break; }
                  }
                }
                if (!ok) continue;
                const r = el.getBoundingClientRect();
                hits.push({x: r.x + r.width / 2, y: r.y + r.height / 2});
              }
              return hits.length ? hits[hits.length - 1] : null;
            }""", {"selector": selector, "label": label})
        except Exception:
            box = None
        if not box:
            return False
        slot.page.mouse.click(box["x"], box["y"])
        slot.page.wait_for_timeout(random.randint(700, 1100))
        return True

    _IMAGE_SKILL_BTN_JS = r"""() => {
      const vis = el => {
        if (!el) return false;
        const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0 && r.bottom > 0 && r.top < window.innerHeight;
      };
      const inSidebar = el => !!el.closest('aside, nav, [data-testid*="sidebar"], [data-testid*="sider"]');
      const pack = el => {
        const r = el.getBoundingClientRect();
        return {
          x: r.x + r.width / 2,
          y: r.y + r.height / 2,
          rx: Math.round(r.x),
          ry: Math.round(r.y),
          ready: document.readyState,
        };
      };
      const direct = document.querySelector('button[data-testid="skill_bar_button_3"]');
      if (direct && vis(direct) && (direct.textContent || '').trim() === '图片生成') {
        return pack(direct);
      }
      const composer = document.querySelector('[data-testid="chat_input"]') ||
                       document.querySelector('[data-testid="chat_input_input"]') ||
                       document.querySelector('textarea') ||
                       document.querySelector('[contenteditable="true"]');
      const cr = composer ? composer.getBoundingClientRect() : null;
      const cands = [];
      for (const el of document.querySelectorAll('button, [role="button"]')) {
        if (!vis(el) || inSidebar(el)) continue;
        if ((el.textContent || '').trim() !== '图片生成') continue;
        const r = el.getBoundingClientRect();
        const dist = cr ? Math.abs(r.y - cr.bottom) : 0;
        cands.push({el, dist});
      }
      if (!cands.length) return null;
      cands.sort((a, b) => a.dist - b.dist);
      return pack(cands[0].el);
    }"""

    def _wait_image_labels(self, slot: WorkerPage, timeout_s: float = 3.5) -> dict:
        deadline = time.time() + timeout_s
        while True:
            labels = self._image_labels(slot)
            if labels.get("model"):
                return labels
            if time.time() >= deadline:
                return labels
            slot.page.wait_for_timeout(250)

    def _try_open_image_skill(self, slot: WorkerPage, *, wait_s: float = 3.5) -> dict:
        """Click 图片生成 only after its toolbar coordinate settles (no layout-shift miss)."""
        page = slot.page
        labels = self._image_labels(slot)
        if labels.get("model"):
            return labels

        try:
            page.bring_to_front()
        except Exception:
            pass

        # Wait until readyState=complete and the skill button stops shifting
        # right as Doubao injects sibling pills (对话 / 项目) to its left.
        stable_deadline = time.time() + 5.0
        last_pos = None
        stable_hits = 0
        btn_info = None
        while time.time() < stable_deadline:
            try:
                btn_info = page.evaluate(self._IMAGE_SKILL_BTN_JS)
            except Exception:
                btn_info = None
            if btn_info:
                pos = (btn_info["rx"], btn_info["ry"])
                if btn_info.get("ready") == "complete":
                    if last_pos is not None and abs(pos[0] - last_pos[0]) <= 1 and abs(pos[1] - last_pos[1]) <= 1:
                        stable_hits += 1
                    else:
                        stable_hits = 0
                    last_pos = pos
                    if stable_hits >= 2:
                        break
                else:
                    last_pos = pos
                    stable_hits = 0
            page.wait_for_timeout(250)

        if not btn_info:
            return self._image_labels(slot)

        # Re-read coordinates immediately before clicking to eliminate any last-ms shift.
        try:
            fresh = page.evaluate(self._IMAGE_SKILL_BTN_JS) or btn_info
            page.mouse.click(fresh["x"], fresh["y"])
        except Exception:
            pass

        labels = self._wait_image_labels(slot, timeout_s=wait_s)
        if labels.get("model"):
            return labels

        # Fallback: direct DOM .click() on the exact button in case humanized mouse
        # travel crossed a late layout shift or transparent overlay.
        try:
            clicked_dom = bool(page.evaluate("""() => {
              const vis = el => {
                if (!el) return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
              };
              const inSidebar = el => !!el.closest('aside, nav, [data-testid*="sidebar"], [data-testid*="sider"]');
              const direct = document.querySelector('button[data-testid="skill_bar_button_3"]');
              if (direct && vis(direct) && (direct.textContent || '').trim() === '图片生成') {
                direct.click();
                return true;
              }
              for (const el of document.querySelectorAll('button, [role="button"]')) {
                if (!vis(el) || inSidebar(el)) continue;
                if ((el.textContent || '').trim() === '图片生成') {
                  el.click();
                  return true;
                }
              }
              return false;
            }"""))
        except Exception:
            clicked_dom = False
        if clicked_dom:
            labels = self._wait_image_labels(slot, timeout_s=2.0)
        return labels

    def _ensure_image_skill(self, slot: WorkerPage, model: str, ratio: str) -> None:
        """Open 图片生成 and pin model + ratio through the real dropdowns."""
        page = slot.page
        labels = self._image_labels(slot)
        if not labels.get("model"):
            labels = self._try_open_image_skill(slot, wait_s=3.5)
        if not labels.get("model"):
            # Recover from stray popovers, old threads without the skill bar, or
            # a misclick into a sibling pill (e.g. 项目/对话) during late hydration.
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
            self._dismiss_overlays(slot)
            self._goto_new_chat(slot)
            slot.thread_turns = 0
            slot.thread_kind = None
            labels = self._try_open_image_skill(slot, wait_s=4.5)
        if not labels.get("model"):
            try:
                diag = page.evaluate("""() => ({
                  url: location.href,
                  ready: document.readyState,
                  hasSkillBtn: !!document.querySelector('button[data-testid="skill_bar_button_3"]'),
                })""")
                self._log("标签页 %d 打开「图片生成」面板失败诊断: %s" % (slot.index + 1, diag))
            except Exception:
                pass
            raise DoubaoError("未能打开豆包「图片生成」面板，已拒绝发送（避免回落到默认生图模型）")

        if labels["model"]["text"] != model:
            page.mouse.click(labels["model"]["x"], labels["model"]["y"])
            page.wait_for_timeout(random.randint(700, 1100))
            if not self._click_menu_option(slot, '[role="menuitem"]', model):
                page.keyboard.press("Escape")
                raise DoubaoError("「模型」下拉中找不到 %s，已拒绝发送" % model)
            labels = self._image_labels(slot)
            if not labels.get("model") or labels["model"]["text"] != model:
                raise DoubaoError("选择模型 %s 后界面仍显示 %r，已拒绝发送"
                                  % (model, (labels.get("model") or {}).get("text")))
            self._log("标签页 %d 已在「模型」下拉中选中 %s" % (slot.index + 1, model))

        want = ratio if ratio in UI_RATIO_LABELS else "auto"
        if ratio not in ("", "auto") and want == "auto":
            self._log("比例 %s 不在豆包可选列表中，改用自动比例" % ratio)
        want_prefix = "自动比例" if want == "auto" else want
        is_want = lambda s: s == want_prefix or s.startswith(want_prefix + " ")
        cur = (labels.get("ratio") or {}).get("text") or ""
        if not labels.get("ratio"):
            try:
                row = page.evaluate("""() => { const t = document.querySelector('textarea, [contenteditable=\"true\"]');
                  let n = t; for (let i = 0; i < 6 && n && n.parentElement; i++) n = n.parentElement;
                  return n ? (n.innerText || '').replace(/\\s+/g, ' ').slice(0, 160) : ''; }""")
            except Exception:
                row = ""
            raise DoubaoError("未找到「比例」按钮，已拒绝发送（输入区：%s）" % row)
        if not is_want(cur) or "透明背景" in cur:
            page.mouse.click(labels["ratio"]["x"], labels["ratio"]["y"])
            page.wait_for_timeout(random.randint(700, 1100))
            if not is_want(cur):
                if not self._click_menu_option(slot, "button", "自动" if want == "auto" else want):
                    page.keyboard.press("Escape")
                    raise DoubaoError("「比例」面板中找不到 %s，已拒绝发送" % want)
            if "透明背景" in ((self._image_labels(slot).get("ratio") or {}).get("text") or cur):
                self._click_menu_option(slot, '[role="menuitemradio"]', "保留背景")
            labels = self._image_labels(slot)
            if (labels.get("ratio") or {}).get("open") or page.evaluate(
                    "() => !!document.querySelector('[data-radix-popper-content-wrapper],[role=\"menu\"]')"):
                page.keyboard.press("Escape")
                page.wait_for_timeout(500)
                labels = self._image_labels(slot)
            cur = (labels.get("ratio") or {}).get("text") or ""
            if not is_want(cur):
                raise DoubaoError("选择比例 %s 后界面显示 %r，已拒绝发送" % (want, cur))
            self._log("标签页 %d 已选比例：%s" % (slot.index + 1, cur))
        if not labels.get("model") or labels["model"]["text"] != model:
            raise DoubaoError("设置比例后模型变为 %r，已拒绝发送"
                              % ((labels.get("model") or {}).get("text")))
        if (labels.get("model") or {}).get("open") or (labels.get("ratio") or {}).get("open"):
            page.keyboard.press("Escape")
            page.wait_for_timeout(400)

    def _start_ui_turn(self, slot: WorkerPage, task: dict) -> None:
        """Prepare a clean thread in the tab and submit through the composer."""
        page = slot.page
        try:
            page.bring_to_front()
        except Exception:
            pass
        work = bool(task.get("work"))
        target_kind = "work" if work else ("image" if task.get("image_model") else "chat")
        image_skill = (not work) and bool(task.get("image_model"))
        slot.ui_guard = None
        slot.ui_guard_violation = None
        slot.ui_guard_seen = None

        limit_ok = (self.reuse_max_turns == 0) or (slot.thread_turns < self.reuse_max_turns)
        conv_key = (task.get("user") or "").strip()
        in_work_tab = self._work_tab_active(slot)
        same_surface = (
            slot.thread_kind == target_kind
            and slot.thread_key == conv_key
            and (
                (work and slot.work_mode and in_work_tab)
                or (not work and not in_work_tab)
            )
        )
        can_reuse = (
            self.reuse_conversation
            and target_kind in ("work", "image")
            and not task.get("conversation_id")
            and not task.get("fresh_conversation")
            and limit_ok
            and same_surface
        )

        if not can_reuse:
            if self.reuse_conversation and slot.thread_kind == target_kind and not limit_ok:
                self._log("标签页 %d 已在同一对话连续生成 %d 轮，自动新开对话防止卡顿"
                          % (slot.index + 1, slot.thread_turns))
            # Start a fresh thread when the tab already has a prior turn so
            # prompts from earlier requests do not pollute the new turn.
            if slot.turns > 0 and not task.get("conversation_id"):
                self._start_new_thread(slot, work=work)
            if work:
                self._pick_work_tab(slot)
            else:
                self._ensure_chat_tab(slot)

        if work:
            effort = WORK_EFFORT_NAMES.get(
                task.get("reasoning_effort") or WORK_REASONING_EFFORT, "low")
            if slot.effort != effort:
                self._set_effort(slot, effort)
                slot.effort = effort
            if not self._work_tab_active(slot):
                raise DoubaoError("设置推理强度后“工作模式”丢失，已拒绝发送")

        ui_ratio = task.get("ratio") or "auto"
        if image_skill:
            ui_ratio = ui_ratio if ui_ratio in UI_RATIO_LABELS else "auto"
            self._ensure_image_skill(slot, task["image_model"], ui_ratio)
        elif not work:
            # Ensure a plain chat turn is not stuck inside the 图片生成 composer.
            try:
                exit_box = page.evaluate("""() => {
                  const el = document.querySelector('[data-testid="skill_input_exit_button"]');
                  if (!el) return null;
                  const r = el.getBoundingClientRect();
                  if (!r.width || !r.height) return null;
                  return {x: r.x + r.width - 10, y: r.y + r.height / 2};
                }""")
                if exit_box:
                    page.mouse.click(exit_box["x"], exit_box["y"])
                    page.wait_for_timeout(600)
            except Exception:
                pass

        prompt_text = task["prompt"]
        if task.get("work") or task.get("image_model"):
            # In the 图片生成 composer the text goes straight to Seedream (same as
            # the fetch body), so no chat-style "请只生成1张图片：" prefix.
            prompt_text = self._prepare_image_prompt(
                prompt_text,
                ratio=task.get("ratio") or "auto",
                forced=bool(task.get("ratio_forced")),
                single_image=(task.get("n", 1) <= 1),
                work=work,
                ui_mode=not image_skill,
                inject_guard=self.inject_single_image_guard,
                preserve_newlines=False,
            )

        dom_keys = page.evaluate("""() => {
          const imgKey = u => {
            const s = String(u || '');
            const m = s.match(/rc_gen_image\\/([^~/?#.]+)/);
            return m ? ('rc_gen_image/' + m[1]) : s.split('?')[0].split('~')[0];
          };
          const out = new Set();
          for (const i of document.querySelectorAll('img')) {
            for (const u of [i.src, i.currentSrc]) {
              if (u && /rc_gen_image/.test(u)) out.add(imgKey(u));
            }
          }
          return Array.from(out);
        }""")
        slot.seen_image_keys.update(k for k in (dom_keys or []) if k)
        task["_baseline"] = sorted(slot.seen_image_keys)
        slot.responses.clear()
        slot.fallback_responses.clear()
        slot.finished_req_ids.clear()
        task["_quiet"] = 0
        task["_last_tail"] = ""
        task["_grace_used"] = False
        task["_reused_ui"] = bool(can_reuse)
        task["_fresh_since"] = 0.0
        task["_wait_eof_since"] = 0.0
        task["_resp_done_at"] = 0.0
        task["_sse_text"] = None
        slot.pending_prompt = prompt_text
        self._dismiss_overlays(slot)

        # Click the composer so Camoufox's humanize=True produces a natural
        # pointer path; fall back to focus() when no usable coordinates exist.
        _COMPOSER_SEL_JS = """() => {
          const el = document.querySelector('[data-testid="chat_input_input"] textarea') ||
                     document.querySelector('[data-testid="chat_input_input"] [contenteditable="true"]') ||
                     document.querySelector('textarea') ||
                     document.querySelector('[contenteditable="true"]');
          if (!el) return null;
          try { el.scrollIntoView({block: 'center', inline: 'nearest'}); } catch (e) {}
          const r = el.getBoundingClientRect();
          if (!r.width || !r.height) return null;
          return {x: r.x + Math.min(r.width / 2, 120), y: r.y + r.height / 2};
        }"""
        _FOCUS_COMPOSER_JS = """() => {
          const el = document.querySelector('[data-testid="chat_input_input"] textarea') ||
                     document.querySelector('[data-testid="chat_input_input"] [contenteditable="true"]') ||
                     document.querySelector('textarea') ||
                     document.querySelector('[contenteditable="true"]');
          if (el) el.focus();
        }"""
        box = None
        try:
            box = page.evaluate(_COMPOSER_SEL_JS)
        except Exception:
            box = None
        if box:
            try:
                page.mouse.click(box["x"], box["y"])
            except Exception:
                page.evaluate(_FOCUS_COMPOSER_JS)
        else:
            page.evaluate(_FOCUS_COMPOSER_JS)
        # insert_text keeps long prompts at millisecond speed (no fake typing).
        page.keyboard.insert_text(prompt_text)
        page.wait_for_timeout(random.randint(450, 900))
        # Verify text actually landed in the composer (e.g. if a stray popover
        # swallowed the first click); re-focus and retry once if empty.
        try:
            entered = page.evaluate("""() => {
              const el = document.querySelector('[data-testid="chat_input_input"] textarea') ||
                         document.querySelector('[data-testid="chat_input_input"] [contenteditable="true"]') ||
                         document.querySelector('textarea') ||
                         document.querySelector('[contenteditable="true"]');
              if (!el) return '';
              return (el.value !== undefined ? el.value : el.innerText || '').trim();
            }""")
        except Exception:
            entered = prompt_text
        if not entered:
            page.keyboard.press("Escape")
            page.wait_for_timeout(300)
            if box:
                try:
                    page.mouse.click(box["x"], box["y"])
                except Exception:
                    page.evaluate(_FOCUS_COMPOSER_JS)
            else:
                page.evaluate(_FOCUS_COMPOSER_JS)
            page.wait_for_timeout(200)
            page.keyboard.insert_text(prompt_text)
            page.wait_for_timeout(random.randint(450, 900))
            try:
                entered2 = page.evaluate("""() => {
                  const el = document.querySelector('[data-testid="chat_input_input"] textarea') ||
                             document.querySelector('[data-testid="chat_input_input"] [contenteditable="true"]') ||
                             document.querySelector('textarea') ||
                             document.querySelector('[contenteditable="true"]');
                  if (!el) return '';
                  return (el.value !== undefined ? el.value : el.innerText || '').trim();
                }""")
            except Exception:
                entered2 = prompt_text
            if not entered2:
                slot.reset_ui_thread()
                raise DoubaoError("无法向豆包输入框写入提示词，已放弃本次发送", transport="ui")

        if work and not self._work_tab_active(slot):
            raise DoubaoError("发送前“工作模式”丢失，已拒绝发送")
        if not work and self._work_tab_active(slot):
            raise DoubaoError("发送前检测到页面处于“工作模式”，已拒绝发送（避免免费渠道误扣积分）")
        if image_skill:
            labels = self._image_labels(slot)
            if not labels.get("model") or labels["model"]["text"] != task["image_model"]:
                raise DoubaoError("发送前「模型」显示为 %r 而不是 %s，已拒绝发送"
                                  % ((labels.get("model") or {}).get("text"), task["image_model"]))
            slot.ui_guard = {"model": task["image_model"],
                             "ratio": "" if ui_ratio == "auto" else ui_ratio}
        page.keyboard.press("Enter")
        # Verify submission actually fired; if the composer still holds the text
        # and no /chat/completion request fired, fall back to clicking the send button.
        page.wait_for_timeout(450)
        if not slot.responses and not slot.fallback_responses:
            try:
                still_has_text = bool(page.evaluate("""() => {
                  const el = document.querySelector('[data-testid="chat_input_input"] textarea') ||
                             document.querySelector('[data-testid="chat_input_input"] [contenteditable="true"]') ||
                             document.querySelector('textarea') ||
                             document.querySelector('[contenteditable="true"]');
                  if (!el) return false;
                  const val = (el.value !== undefined ? el.value : el.innerText || '').trim();
                  return val.length > 0;
                }"""))
            except Exception:
                still_has_text = False
            if still_has_text:
                try:
                    send_box = page.evaluate("""() => {
                      const selectors = [
                        '[data-testid="chat_input_send_button"]',
                        'button[data-testid*="send"]',
                        'button[aria-label*="发送"]',
                        'button[type="submit"]',
                      ];
                      for (const sel of selectors) {
                        const el = document.querySelector(sel);
                        if (!el || el.disabled) continue;
                        const r = el.getBoundingClientRect();
                        if (r.width > 0 && r.height > 0) {
                          return {x: r.x + r.width / 2, y: r.y + r.height / 2};
                        }
                      }
                      return null;
                    }""")
                    if send_box:
                        page.mouse.click(send_box["x"], send_box["y"])
                        self._log("标签页 %d 回车未直接发送，已补点发送按钮" % (slot.index + 1))
                except Exception:
                    pass
        slot.turns += 1
        slot.thread_kind = target_kind
        slot.thread_key = conv_key
        slot.thread_turns = (slot.thread_turns + 1) if can_reuse else 1
        task["_started"] = time.time()
        task["_next_poll_at"] = 0.0

    def _remember_slot_images(self, slot: WorkerPage, images: list[dict]) -> None:
        for img in images or []:
            if not isinstance(img, dict):
                continue
            ident = _image_identity(str(img.get("url") or ""))
            if ident:
                slot.seen_image_keys.add(ident)
            raw_key = str(img.get("key") or "").strip()
            if raw_key:
                key_ident = _image_identity(raw_key)
                if key_ident:
                    slot.seen_image_keys.add(key_ident)

    def _late_images(self, slot: WorkerPage, task: dict) -> list:
        try:
            found = slot.page.evaluate("""(base) => {
              const imgKey = u => {
                const s = String(u || '');
                const m = s.match(/rc_gen_image\\/([^~/?#.]+)/);
                return m ? ('rc_gen_image/' + m[1]) : s.split('?')[0].split('~')[0];
              };
              const seen = new Set(base);
              const out = [];
              document.querySelectorAll('img').forEach(i => {
                const src = i.currentSrc || i.src || '';
                if (!/rc_gen_image/.test(src)) return;
                const k = imgKey(src);
                if (!k || seen.has(k)) return;
                const w = i.naturalWidth || 0, h = i.naturalHeight || 0;
                // Keep decoded images >= 400px, or freshly-inserted rc_gen_image
                // nodes still decoding (naturalWidth===0) as a last-chance fallback.
                if (w > 0 && h > 0 && (w < 400 || h < 400)) return;
                seen.add(k);
                out.push({url: src, width: w || null, height: h || null});
              });
              return out;
            }""", task.get("_baseline") or [])
        except Exception:
            return []
        return [{"url": r["url"], "key": None, "width": r["width"],
                 "height": r["height"], "id": None} for r in found]

    def _poll_ui_turn(self, slot: WorkerPage, task: dict) -> bool:
        page = slot.page
        deadline = task["_started"] + task["timeout"]
        now = time.time()

        cancel_ev = task.get("_cancel")
        if cancel_ev is not None and cancel_ev.is_set():
            slot.reset_ui_thread()
            raise DoubaoError("客户端已取消请求", transport="ui")

        if slot.ui_guard_violation:
            reason = slot.ui_guard_violation
            slot.ui_guard_violation = None
            slot.ui_guard = None
            raise DoubaoError("已拦截并取消本次生图请求：%s（不会用默认模型出图）" % reason, transport="ui")
        if slot.ui_guard_seen and not task.get("_guard_logged"):
            task["_guard_logged"] = True
            self._log("标签页 %d 已核验页面请求：chat_ability.model=%s ratio=%s"
                      % (slot.index + 1, slot.ui_guard_seen[0], slot.ui_guard_seen[1] or "auto"))
        if not slot.responses and slot.fallback_responses and (now - task["_started"]) > 2.5:
            slot.responses.extend(slot.fallback_responses)
            slot.fallback_responses.clear()
            self._log("标签页 %d 提示词精确匹配未命中，已接管本标签页捕获的 /chat/completion 响应" % (slot.index + 1))

        if (now - task["_started"] > 25 and not slot.responses and not slot.fallback_responses):
            had_guard = slot.ui_guard is not None
            slot.ui_guard = None
            slot.reset_ui_thread()
            hint = ""
            try:
                diag = page.evaluate("""() => {
                  const t = (document.body.innerText || '').slice(0, 600);
                  if (/登录|扫码登录|手机号登录/.test(t) && !document.querySelector('[data-testid="chat_input_input"]')) return '页面可能需要重新登录';
                  return '';
                }""")
                if diag:
                    hint = "（%s）" % diag
            except Exception:
                pass
            label = "生图" if had_guard else ("工作模式" if task.get("work") else "对话")
            raise DoubaoError("按下发送后 25 秒内页面未发出%s请求%s，已放弃本次任务" % (label, hint), transport="ui")

        if now > deadline:
            if not task["_grace_used"]:
                task["_grace_used"] = True
                task["_grace_deadline"] = now + GRACE_SECONDS
                self._log("已达超时阈值，进入 %.0f 秒宽限等待" % GRACE_SECONDS)
            elif now > task.get("_grace_deadline", now):
                produced = self._late_images(slot, task)
                if produced:
                    task["result"] = {
                        "events": [], "images": produced,
                        "text": "", "raw_length": 0, "transport": "ui-late",
                        "note": "image arrived after the deadline",
                    }
                    return True
                task["error"] = (
                    "TIMEOUT_MAY_HAVE_IMAGE: 在 %.0fs (+%.0fs 宽限期) 内未收到完成结果。"
                    "豆包后台可能仍在出图并消耗积分，请先检查对话记录再决定是否重试。"
                    % (task["timeout"], GRACE_SECONDS))
                task["error_transport"] = "ui"
                return True

        # Non-blocking throttle: return to _loop() immediately instead of calling
        # page.wait_for_timeout(1200) so concurrent fetch/SSE tabs never stall.
        if now < task.get("_next_poll_at", 0.0):
            return False

        if not slot.responses:
            task["_next_poll_at"] = now + 0.4
            return False

        is_img_turn = bool(task.get("work") or task.get("image_model"))
        resp = slot.responses[-1]
        resp_finished = id(resp.request) in slot.finished_req_ids

        # Fast & authoritative path: once the SSE stream for THIS request has
        # finished, parse its response body directly instead of relying on DOM
        # heuristics that can pick up a previous turn's image in reused tabs.
        if resp_finished:
            if task.get("_sse_text") is None:
                try:
                    task["_sse_text"] = resp.text()
                except Exception as exc:
                    self._log("读取响应流失败: %s" % exc)
                    task["_sse_text"] = ""
                task["_resp_done_at"] = now
            text = task["_sse_text"]
            sse_events = parse_sse(text)
            sse_error = find_error(sse_events)
            sse_images = extract_images(sse_events)
            rendered = []
            if is_img_turn and not sse_images and not sse_error:
                rendered = self._late_images(slot, task)
                if not rendered and (now - (task.get("_resp_done_at") or now)) < 4.0:
                    task["_next_poll_at"] = now + 0.8
                    return False
            res = self._build_ui_result(task, text, rendered)
            self._remember_slot_images(slot, res.get("images") or [])
            self._remember_slot_images(slot, rendered)
            if is_img_turn and not res.get("images"):
                slot.reset_ui_thread()
            task["result"] = res
            return True

        state = page.evaluate("""(base) => {
          const imgKey = u => {
            const s = String(u || '');
            const m = s.match(/rc_gen_image\\/([^~/?#.]+)/);
            return m ? ('rc_gen_image/' + m[1]) : s.split('?')[0].split('~')[0];
          };
          const seen = new Set(base);
          const fresh = Array.from(document.querySelectorAll('img')).filter(i => {
            const src = i.currentSrc || i.src || '';
            if (!/rc_gen_image/.test(src)) return false;
            if ((i.naturalWidth||0) < 400 || (i.naturalHeight||0) < 400) return false;
            const k = imgKey(src);
            return !!k && !seen.has(k);
          });
          const body = document.body.innerText || '';
          const tail = body.slice(-300);
          return {fresh: fresh.length, tail,
                  busy: /正在生成图片|正在思考|生成中|处理中|正在调度资源/.test(tail)};
        }""", task["_baseline"])

        # Never interrupt an active generation while SSE is still streaming and
        # the page explicitly reports it is thinking/generating.
        if state["busy"]:
            task["_quiet"] = 0
            task["_wait_eof_since"] = 0.0
            task["_last_tail"] = state["tail"]
            task["_next_poll_at"] = now + 1.2
            return False
        elif state["fresh"] >= 1:
            if not task.get("_fresh_since"):
                task["_fresh_since"] = now
            task["_quiet"] += 1
            min_fresh_elapsed = 15.0 if is_img_turn else 3.0
            if task["_quiet"] < 3 or (now - task["_started"]) < min_fresh_elapsed:
                task["_next_poll_at"] = now + 1.2
                return False
        elif state["tail"] == task["_last_tail"]:
            task["_quiet"] += 1
            min_wait = 35 if is_img_turn else 6
            if task["_quiet"] < 3 or (now - task["_started"]) < min_wait:
                task["_next_poll_at"] = now + 1.2
                return False
        else:
            task["_quiet"] = 0
            task["_wait_eof_since"] = 0.0
            task["_last_tail"] = state["tail"]
            task["_next_poll_at"] = now + 1.2
            return False

        if not task.get("_wait_eof_since"):
            task["_wait_eof_since"] = now
        wait_eof = now - task["_wait_eof_since"]
        # Give work/image SSE streams generous time to close naturally so we
        # prefer the request-scoped SSE payload over DOM fallback.
        eof_grace = 15.0 if is_img_turn else 4.5
        if wait_eof < eof_grace:
            task["_next_poll_at"] = now + 0.8
            return False

        text = ""
        rendered = self._late_images(slot, task)
        if not rendered:
            try:
                text = resp.text()
            except Exception as exc:
                self._log("读取响应流失败: %s" % exc)
        else:
            self._log("标签页 %d 图片已渲染完成但响应流尚未关闭，直接使用页面结果避免阻塞其它标签页" % (slot.index + 1))

        res = self._build_ui_result(task, text, rendered)
        self._remember_slot_images(slot, res.get("images") or [])
        self._remember_slot_images(slot, rendered)
        # Never reuse a tab whose SSE stream was still open when we returned,
        # otherwise its trailing output will pollute the next turn.
        slot.reset_ui_thread()
        task["result"] = res
        return True

    def _build_ui_result(self, task: dict, text: str, rendered: list) -> dict:
        events = parse_sse(text)
        error = find_error(events)
        if error:
            raise DoubaoError(_format_upstream_error(error),
                              code=error["code"], risk_control=_is_risk_error(error),
                              transport="ui", decision=error.get("decision"))

        images = extract_images(events)
        if not images and rendered:
            images = [{"url": r["url"], "key": None,
                       "width": r["width"], "height": r["height"], "id": None}
                      for r in rendered]

        reply = extract_text(events)
        if task.get("work") and not images:
            if any(w in reply for w in ("免费额度已用完", "今日图片生成免费额度", "额度已用完", "开通订阅畅享")):
                raise DoubaoError(
                    "请求意外回落到了对话模式并触发每日免费额度上限（未消耗积分）: %s"
                    % reply[:160])

        return {"events": events, "images": images,
                "text": reply, "raw_length": len(text),
                "transport": "ui",
                "reused_conversation": bool(task.get("_reused_ui"))}
