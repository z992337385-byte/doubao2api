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

import hashlib
import json
import os
import random
import re
import shutil
import signal
import subprocess
import sys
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
    "browser.sessionstore.resume_from_crash": False,
    "media.gmp-widevinecdm.enabled": False,
    "media.gmp-gmpopenh264.enabled": False,
    "places.history.enabled": False,
}

# block_type values observed in the SSE stream
BLOCK_TEXT = 10000
BLOCK_THINKING = 10040
BLOCK_CREATION = 2074

# How long a 710022004 hit on the fetch path keeps us on the UI path. Upstream
# risk control burns a "device score" per rejected fetch; exponential backoff
# (30m -> 60m -> 2h -> 4h) prevents repeatedly probing the guarded endpoint.
FETCH_RISK_BYPASS_SECONDS = 1800.0
FETCH_RISK_BACKOFF_STEPS = (1800.0, 3600.0, 7200.0, 14400.0)

# Invalidate cached query_template after long idle or host sleep/clock jump so
# stale msToken/device params are refreshed before hitting fetch again.
TEMPLATE_IDLE_EXPIRE_SECONDS = 1800.0
SLEEP_JUMP_SECONDS = 300.0

# Periodic lightweight primary-tab reload to reclaim SPA heap memory when idle.
PRIMARY_TAB_RECYCLE_TURNS = 50
PRIMARY_TAB_RECYCLE_SECONDS = 6 * 3600.0

_AUTH_COOKIE_NAMES = ("sessionid", "sessionid_ss", "sid_tt")
_AUTH_CLEAR_NAMES = (
    "sessionid", "sessionid_ss", "sid_tt", "sid_guard",
    "uid_tt", "uid_tt_ss", "multi_sids",
    "passport_auth_status", "passport_auth_status_ss",
    "sid_ucp_v1", "ssid_ucp_v1", "store-idc", "store-region",
)
_DEVICE_COOKIE_NAMES = {
    "s_v_web_id", "ttwid", "__ac_nonce", "__ac_signature",
    "msToken", "passport_csrf_token", "passport_csrf_token_default",
}
_COOKIE_SEED_MARKER = ".doubao_cookie_seed.json"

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
                 decision: Any = None, http_status: int | None = None):
        super().__init__(message)
        self.code = code
        self.risk_control = risk_control
        # Which channel produced the failure ("fetch" / "ui"). Kept separate from
        # risk_control so the server can show it in the failed request record.
        self.transport = transport or ""
        # Raw upstream "decision" blob (e.g. {"type": "verify", ...}), used to
        # explain 710022004 without dumping the whole SSE frame.
        self.decision = decision
        # Optional HTTP status override (e.g. 401 session_expired, 429 cooldown).
        self.http_status = http_status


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
# immediately and multiple tabs can run requests in parallel. Uses a rolling
# chunk queue drained on each poll so large SSE streams neither truncate at
# 4 MB nor retain megabytes in JS heap after completion.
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
    chunksBuf: [],
    bufferedChars: 0,
    totalChars: 0,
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
        if (piece) {
          state.chunksBuf.push(piece);
          state.bufferedChars += piece.length;
          state.totalChars += piece.length;
          state.chunks += 1;
          if (!state.endedEventAt) {
            sseTail = (sseTail + piece).slice(-256);
            if (endEventRe.test(sseTail)) {
              state.endedEventAt = Date.now();
            }
          }
        }
        // Guard only against runaway un-drained buffers or extreme 32 MB streams.
        if (state.bufferedChars > 16000000 || state.totalChars > 32000000) {
          try { ctrl.abort("size_limit"); } catch (e) {}
          break;
        }
      }
      const tailPiece = dec.decode();
      if (tailPiece) {
        state.chunksBuf.push(tailPiece);
        state.bufferedChars += tailPiece.length;
        state.totalChars += tailPiece.length;
      }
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
    return {missing: true, done: true, status: 0, error: "fetch state lost", chunks: 0, offset: offset, delta: ""};
  }
  if (!s.done && s.endedEventAt && (Date.now() - s.endedEventAt) > 1500) {
    try { s.ctrl.abort(); } catch (e) {}
    s.done = true;
  }
  const delta = s.chunksBuf.length ? s.chunksBuf.join("") : "";
  s.chunksBuf.length = 0;
  s.bufferedChars = 0;
  const res = {
    done: s.done,
    status: s.status,
    error: s.error,
    chunks: s.chunks,
    offset: s.totalChars,
    delta: delta
  };
  if (s.done) {
    try { delete window.__dbfetch; } catch (e) { window.__dbfetch = null; }
  }
  return res;
}
"""

ABORT_FETCH_JS = r"""
({reqId, reason}) => {
  const s = window.__dbfetch;
  if (s && (!reqId || s.id === reqId)) {
    if (s.ctrl) {
      try { s.ctrl.abort(reason || "cancelled"); } catch (e) {}
    }
    s.done = true;
    if (s.chunksBuf) s.chunksBuf.length = 0;
    s.bufferedChars = 0;
    try { delete window.__dbfetch; } catch (e) { window.__dbfetch = null; }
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
    """Pull generated images out of the SSE stream (both block 2074 and 10084).

    Deduplicates by canonical ``_image_identity(url)`` and always keeps the
    highest-quality variant (``ori > preview > thumb``, then resolution) so a
    later thumbnail update never overwrites an original full-resolution URL.
    """
    found: dict[str, dict] = {}
    scores: dict[str, tuple[int, int, int, int]] = {}
    alias_map: dict[str, str] = {}

    def _dim(obj: dict, field: str) -> int:
        try:
            return int(obj.get(field) or 0)
        except (TypeError, ValueError):
            return 0

    def take(image: dict, item_id: str | None, *, from_creation: bool = False) -> None:
        if not isinstance(image, dict):
            return
        ori_obj = image.get("image_ori") if isinstance(image.get("image_ori"), dict) else {}
        ori_raw_obj = image.get("image_ori_raw") if isinstance(image.get("image_ori_raw"), dict) else {}
        preview_obj = image.get("image_preview") if isinstance(image.get("image_preview"), dict) else {}
        thumb_obj = image.get("image_thumb") if isinstance(image.get("image_thumb"), dict) else {}

        # Select best quality tier inside this image payload: ori > preview > thumb.
        ori_cands = [o for o in (ori_obj, ori_raw_obj) if str(o.get("url") or "").strip()]
        chosen = None
        tier = 0
        if ori_cands:
            chosen = max(ori_cands, key=lambda o: _dim(o, "width") * _dim(o, "height"))
            tier = 3
        elif str(preview_obj.get("url") or "").strip():
            chosen = preview_obj
            tier = 2
        elif str(thumb_obj.get("url") or "").strip():
            chosen = thumb_obj
            tier = 1
        if not chosen:
            return

        url = str(chosen.get("url") or "").strip()
        if not url:
            return
        width = (
            _dim(chosen, "width")
            or _dim(ori_obj, "width")
            or _dim(ori_raw_obj, "width")
            or _dim(preview_obj, "width")
            or _dim(thumb_obj, "width")
        )
        height = (
            _dim(chosen, "height")
            or _dim(ori_obj, "height")
            or _dim(ori_raw_obj, "height")
            or _dim(preview_obj, "height")
            or _dim(thumb_obj, "height")
        )
        # Only drop dimension-less thumbnails inside creation_block; outside creation_block,
        # ignore avatars/icons (e.g. 320x320 bot avatars with missing metadata) unless
        # they carry rc_gen_image or real generated-image dimensions (>= 400px).
        if from_creation:
            if tier < 2 and (not width or not height):
                return
        else:
            is_gen_url = "rc_gen_image" in url
            if not is_gen_url and (width < 400 or height < 400):
                return

        raw_key = str(image.get("key") or "").strip()
        ident = _image_identity(url)
        key_ident = _image_identity(raw_key) if raw_key else ""
        # Normalize canonical dedup key using _image_identity first so re-signed URLs,
        # rotated CDN hosts, and preview/thumb suffixes coalesce into one entry.
        canon = (
            (alias_map.get(ident) if ident else None)
            or (alias_map.get(key_ident) if key_ident else None)
            or (alias_map.get(raw_key) if raw_key else None)
            or ident
            or key_ident
            or raw_key
            or (str(item_id) if item_id else "")
            or url
        )
        for alias in (ident, key_ident, raw_key):
            if alias:
                alias_map[alias] = canon

        cand_score = (tier, width * height, width, height)
        prev = found.get(canon)
        if prev is None:
            found[canon] = {
                "url": url,
                "key": raw_key or None,
                "width": width or None,
                "height": height or None,
                "id": item_id,
            }
            scores[canon] = cand_score
        elif cand_score > scores[canon]:
            found[canon] = {
                "url": url,
                "key": raw_key or prev.get("key"),
                "width": width or prev.get("width"),
                "height": height or prev.get("height"),
                "id": item_id if item_id is not None else prev.get("id"),
            }
            scores[canon] = cand_score
        else:
            # Keep superior URL/resolution; only backfill missing metadata.
            if not prev.get("key") and raw_key:
                prev["key"] = raw_key
            if prev.get("id") is None and item_id is not None:
                prev["id"] = item_id
            if not prev.get("width") and width:
                prev["width"] = width
            if not prev.get("height") and height:
                prev["height"] = height

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            image = node.get("image")
            handled_image = isinstance(image, dict)
            if handled_image:
                take(image, node.get("id"), from_creation=False)
            creation = node.get("creation_block")
            handled_creation = isinstance(creation, dict)
            if handled_creation:
                for item in creation.get("creations") or []:
                    if isinstance(item, dict):
                        take(item.get("image") or {}, item.get("id"), from_creation=True)
            for k, value in node.items():
                if k == "creation_block" and handled_creation:
                    # Never re-traverse creation_block children as non-creation nodes.
                    continue
                if k == "image" and handled_image:
                    continue
                if isinstance(value, (dict, list)):
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                if isinstance(item, (dict, list)):
                    walk(item)

    for ev in events:
        walk(ev.get("data"))
    return list(found.values())


def _parse_patch_op_mode(patch_op: dict) -> str:
    """Interpret explicit patch_op semantics ('replace' | 'append' | 'delete' | 'auto')."""
    if not isinstance(patch_op, dict):
        return "auto"
    for key in ("op_type", "op", "patch_op_type", "action", "patch_type"):
        val = patch_op.get(key)
        if isinstance(val, str):
            low = val.strip().lower()
            if low in ("replace", "set", "overwrite", "full", "patch_type_replace"):
                return "replace"
            if low in ("append", "add", "delta", "concat", "patch_type_append"):
                return "append"
            if low in ("delete", "remove", "clear", "patch_type_delete"):
                return "delete"
    return "auto"


def _event_text_pieces(ev: dict) -> tuple[list[tuple[str, str, str]], list[str], str]:
    """Extract (block_pieces, delta_pieces, brief) from a single SSE event.

    Each entry in ``block_pieces`` is ``(block_id, text, op)`` so callers can
    maintain an ordered dict keyed by ``block_id`` and respect ``patch_op``
    semantics without mixing distinct blocks.
    """
    blocks: list[tuple[str, str, str]] = []
    deltas: list[str] = []
    brief = ""
    name = ev.get("event")
    data = ev.get("data")
    if not isinstance(data, dict):
        return blocks, deltas, brief
    if name == "CHUNK_DELTA" and "text" in data and data["text"]:
        deltas.append(str(data["text"]))
        return blocks, deltas, brief
    if name == "SSE_REPLY_END":
        attr = data.get("msg_finish_attr") or {}
        if attr.get("brief"):
            brief = str(attr["brief"])
        return blocks, deltas, brief
    if name == "FULL_MSG_NOTIFY":
        return blocks, deltas, brief

    def _collect_block(block: Any, op: str, fallback_bid: str = "") -> None:
        if not isinstance(block, dict):
            return
        if block.get("block_type") != BLOCK_TEXT:
            return
        bid = str(block.get("block_id") or fallback_bid or "")
        piece = ((block.get("content") or {}).get("text_block") or {}).get("text")
        if op == "delete":
            blocks.append((bid, "", "delete"))
        elif piece:
            blocks.append((bid, str(piece), op))

    for block in ((data.get("content") or {}).get("content_block") or []):
        _collect_block(block, "auto")

    for patch_op in (data.get("patch_op") or []):
        if not isinstance(patch_op, dict):
            continue
        op = _parse_patch_op_mode(patch_op)
        fallback_bid = str(patch_op.get("block_id") or patch_op.get("patch_object_id") or "")
        value = patch_op.get("patch_value") or {}
        if isinstance(value, dict):
            cblocks = value.get("content_block")
            if isinstance(cblocks, list):
                for block in cblocks:
                    _collect_block(block, op, fallback_bid)
            elif value.get("block_type") == BLOCK_TEXT:
                _collect_block(value, op, fallback_bid)
            elif op == "delete" and fallback_bid:
                blocks.append((fallback_bid, "", "delete"))
    return blocks, deltas, brief


def _apply_block_piece(blocks_by_id: dict[str, str], block_id: str,
                       piece: str, op: str = "auto") -> None:
    """Merge a single text piece into an ordered ``block_id -> text`` map.

    Never drops repeated substrings (no ``piece in acc`` heuristic): only an
    exact duplicate (``piece == acc``) or cumulative snapshot
    (``piece.startswith(acc)``) replaces ``acc`` in ``auto`` mode.
    """
    key = str(block_id or "__default__")
    if op == "delete":
        blocks_by_id.pop(key, None)
        return
    if not piece:
        return
    acc = blocks_by_id.get(key, "")
    if op == "replace":
        blocks_by_id[key] = piece
    elif op == "append":
        blocks_by_id[key] = acc + piece
    else:
        if not acc:
            blocks_by_id[key] = piece
        elif piece == acc:
            blocks_by_id[key] = acc
        elif piece.startswith(acc):
            blocks_by_id[key] = piece
        else:
            blocks_by_id[key] = acc + piece


def _join_blocks(blocks_by_id: dict[str, str]) -> str:
    out = ""
    for text in blocks_by_id.values():
        if not text:
            continue
        if not out:
            out = text
        elif out.endswith("\n") or text.startswith("\n"):
            out += text
        else:
            out += "\n" + text
    return out


def _merge_block_pieces(pieces: list[Any]) -> str:
    """Merge content_block/patch_op pieces by block_id without dropping substrings."""
    blocks_by_id: dict[str, str] = {}
    for item in pieces:
        if isinstance(item, str):
            _apply_block_piece(blocks_by_id, "__default__", item, "auto")
        elif isinstance(item, tuple):
            if len(item) >= 3:
                _apply_block_piece(blocks_by_id, str(item[0] or ""), str(item[1] or ""), str(item[2] or "auto"))
            elif len(item) == 2:
                _apply_block_piece(blocks_by_id, str(item[0] or ""), str(item[1] or ""), "auto")
        elif isinstance(item, dict):
            _apply_block_piece(
                blocks_by_id,
                str(item.get("block_id") or ""),
                str(item.get("text") or ""),
                str(item.get("op") or "auto"),
            )
    return _join_blocks(blocks_by_id)


def extract_text(events: list[dict]) -> str:
    """Collect the assistant's reply from SSE events without duplicating delta + block text."""
    deltas: list[str] = []
    blocks: list[tuple[str, str, str]] = []
    brief = ""
    for ev in events:
        b, d, br = _event_text_pieces(ev)
        blocks.extend(b)
        deltas.extend(d)
        if br:
            brief = br
    # Doubao frequently streams CHUNK_DELTA and ALSO mirrors the same text inside
    # patch_op/content_block snapshots. Prefer CHUNK_DELTA when present; otherwise
    # merge per block_id in order.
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


def _is_auth_error(err: dict) -> bool:
    """True when an upstream error indicates expired/missing login session."""
    code = err.get("code")
    msg = str(err.get("message") or "").lower()
    decision = _parse_decision(err.get("decision"))
    if code in (401, 403, 10001, 10003, 10004, 10008, 700012006,
                "401", "403", "session_expired", "unauthorized", "not_login"):
        return True
    if isinstance(decision, dict):
        dtype = str(decision.get("type") or decision.get("decision_type") or "").lower()
        if dtype in ("login", "relogin", "auth", "session_expired"):
            return True
    return any(
        kw in msg
        for kw in (
            "未登录", "请登录", "重新登录", "登录已过期", "登录失效", "登录超时",
            "登录状态", "session expired", "unauthorized", "not logged in",
            "login required", "token expired",
        )
    )


def _is_risk_error(err: dict) -> bool:
    code = err.get("code")
    msg = str(err.get("message") or "").lower()
    decision = _parse_decision(err.get("decision"))
    if code in (429, 710022004, 710022002):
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
        self.failed_req_ids: set[int] = set()
        self.finished_reqs: list = []
        self.request_dispatched_at: float = 0.0
        self.last_request_failed: str = ""
        self.query_template: dict[str, str] | None = None
        self.query_template_passive: bool = False
        self.web_tab_id: str = str(uuid.uuid4())
        self.bot_id: str = ""
        self.work_mode = False
        self.effort: str | None = None
        self.turns = 0
        self.turns_since_recycle = 0
        self.opened_at: float = time.time()
        self.last_recycled_at: float = time.time()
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
                 user_data_dir: str | None = DEFAULT_USER_DATA_DIR,
                 cooldown_checker: Callable[[], tuple[bool, float, str]] | None = None,
                 on_fetch_risk: Callable[[str], float] | None = None,
                 fetch_blocked_getter: Callable[[], float] | None = None,
                 on_session_expired: Callable[[], None] | None = None):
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

        # Optional externally injected callbacks (safe defaults when None).
        self._cooldown_checker = cooldown_checker
        self._on_fetch_risk = on_fetch_risk
        self._fetch_blocked_getter = fetch_blocked_getter
        self._on_session_expired = on_session_expired

        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._stop = threading.Event()
        self._queue: list[tuple[dict, threading.Event]] = []
        self._queue_lock = threading.Lock()
        self._inflight_lock = threading.Lock()
        self._pid_lock = threading.Lock()
        self._driver_pids: set[int] = set()
        self._active_driver = None

        self._playwright = None
        self._browser = None
        self._context = None
        self._slots: list[WorkerPage] = []
        self._inflight: list[dict] = []
        self._query_template: dict[str, str] | None = None
        self._query_template_passive: bool = False
        self._query_template_updated_at: float = 0.0
        self._template_needs_refresh: bool = False
        self._bot_id: str = DEFAULT_BOT_ID
        # Cached s_v_web_id cookie value so on_request never calls ctx.cookies() synchronously.
        self._cached_fp_cookie: str = str(
            (self._session.get("cookies") or {}).get("s_v_web_id") or ""
        ).strip()
        # Set when fetch trips 710022004; while now < this, auto mode uses UI.
        self._fetch_blocked_until: float = 0.0
        self._fetch_risk_hits: int = 0
        self._next_grow_at: float = 0.0
        self._last_loop_tick_wall: float = time.time()
        self._last_loop_tick_mono: float = time.monotonic()
        self._last_activity_at: float = time.time()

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

    def queue_depth(self) -> int:
        """Return queued + currently executing task count for server backpressure."""
        with self._queue_lock:
            queued = len(self._queue)
        with self._inflight_lock:
            inflight = len(self._inflight)
        return queued + inflight

    # -- helper hooks & process lifecycle ----------------------------------

    def _capture_driver_pid(self, driver) -> None:
        """Record the Playwright driver subprocess PID owned by this worker."""
        if driver is None:
            return
        try:
            conn = getattr(driver, "_connection", None)
            transport = getattr(conn, "_transport", None)
            proc = getattr(transport, "_proc", None)
            pid = getattr(proc, "pid", None)
            if isinstance(pid, int) and pid > 0 and pid != os.getpid():
                with self._pid_lock:
                    self._driver_pids.add(pid)
        except Exception:
            pass

    def _force_kill_browser_processes(self) -> None:
        """Force-terminate recorded driver/browser process trees to release Profile locks."""
        self._capture_driver_pid(self._active_driver)
        self._capture_driver_pid(self._playwright)
        with self._pid_lock:
            pids = sorted(self._driver_pids)
        for pid in pids:
            if pid <= 0 or pid == os.getpid():
                continue
            try:
                if sys.platform == "win32":
                    subprocess.run(
                        ["taskkill", "/PID", str(pid), "/T", "/F"],
                        capture_output=True,
                        timeout=10,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                else:
                    os.kill(pid, signal.SIGKILL)
                self._log("已强杀滞留浏览器驱动进程树 (PID=%d)" % pid)
            except Exception as exc:
                self._log("强杀浏览器驱动进程失败 (PID=%d): %s" % (pid, exc))
        with self._pid_lock:
            self._driver_pids.clear()

    def _check_cooldown(self) -> tuple[bool, float, str]:
        if self._cooldown_checker is None:
            return False, 0.0, ""
        try:
            res = self._cooldown_checker()
            if isinstance(res, tuple) and len(res) >= 3:
                return bool(res[0]), float(res[1] or 0.0), str(res[2] or "")
        except Exception:
            pass
        return False, 0.0, ""

    def _fetch_blocked_remaining(self) -> float:
        rem = max(0.0, self._fetch_blocked_until - time.time())
        if self._fetch_blocked_getter is not None:
            try:
                ext = float(self._fetch_blocked_getter() or 0.0)
                if ext > rem:
                    rem = ext
            except Exception:
                pass
        return rem

    def _record_fetch_risk(self, reason: str) -> float:
        """Record a fetch risk-control hit with exponential backoff (30m->60m->2h->4h)."""
        now = time.time()
        self._fetch_risk_hits += 1
        step_idx = min(self._fetch_risk_hits - 1, len(FETCH_RISK_BACKOFF_STEPS) - 1)
        fallback_dur = FETCH_RISK_BACKOFF_STEPS[step_idx]
        blocked_until = now + fallback_dur
        if self._on_fetch_risk is not None:
            try:
                ext_until = float(self._on_fetch_risk(reason) or 0.0)
                if ext_until > now:
                    blocked_until = ext_until
            except Exception as exc:
                self._log("持久化 fetch 风控退避失败（改用内存退避）: %s" % exc)
        self._fetch_blocked_until = max(self._fetch_blocked_until, blocked_until)
        return max(0.0, self._fetch_blocked_until - now)

    def _notify_session_expired(self, reason: str) -> None:
        self._log("检测到豆包登录态已失效: %s" % reason)
        if self._on_session_expired is not None:
            try:
                self._on_session_expired()
            except Exception as exc:
                self._log("执行登录失效回调异常: %s" % exc)

    def _invalidate_query_templates(self, reason: str) -> None:
        self._query_template = None
        self._query_template_passive = False
        self._query_template_updated_at = 0.0
        self._template_needs_refresh = True
        for s in self._slots:
            s.query_template = None
            s.query_template_passive = False
        self._last_activity_at = time.time()
        self._log(reason)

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
                cancel_ev = task.get("_cancel")
                if cancel_ev is not None:
                    cancel_ev.set()
                task["error"] = "服务已停止"
                done.set()
            self._queue.clear()
        # Cancel every in-flight task and wake waiting callers immediately.
        with self._inflight_lock:
            inflight_copy = list(self._inflight)
        for task in inflight_copy:
            cancel_ev = task.get("_cancel")
            if cancel_ev is not None:
                cancel_ev.set()
            if not task.get("error"):
                task["error"] = "服务已停止"
            done = task.get("_done")
            if done is not None:
                done.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=18)
            if self._thread.is_alive():
                self._log("工作线程在 18 秒内未退出，正在强杀已记录的浏览器/驱动子进程树以释放 Profile 锁")
                self._force_kill_browser_processes()
                self._thread.join(timeout=5)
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
        self._fetch_risk_hits = 0

    def status_snapshot(self) -> dict:
        now = time.time()
        slots = []
        slots_ref = self._slots
        for s in slots_ref:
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
            "fetch_bypass_remaining_s": max(0, int(self._fetch_blocked_remaining())),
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
            "error_http_status": None,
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
                        raise DoubaoError("客户端已取消请求", code="cancelled")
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
                              decision=task.get("error_decision"),
                              http_status=task.get("error_http_status"))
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
                is_sess_expired = isinstance(exc, DoubaoError) and exc.code == "session_expired"
                self.crash_count += 1
                self.last_error = "%s: %s" % (type(exc).__name__, exc)
                self.state = "crashed"
                self._log("浏览器进程异常退出 (%s)" % self.last_error)
                self._fail_inflight("浏览器异常中断: %s" % self.last_error)
                self._shutdown_browser()
                if self._stop.is_set() or not self.auto_restart or is_sess_expired:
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

    def _cleanup_profile_caches(self, profile_dir: str) -> None:
        """Safely prune disposable browser caches before launch (never touch cookies/storage/prefs)."""
        if not profile_dir or not os.path.isdir(profile_dir):
            return
        removed: list[str] = []
        try:
            entries = list(os.scandir(profile_dir))
        except OSError:
            return
        for entry in entries:
            name = entry.name
            if name not in ("startupCache", "cache2") and not name.startswith("gmp-"):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    shutil.rmtree(entry.path, ignore_errors=False)
                else:
                    os.remove(entry.path)
                removed.append(name)
            except OSError:
                pass
        if removed:
            self._log("启动前已安全清理浏览器临时缓存: %s" % ", ".join(sorted(removed)))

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
            self._cleanup_profile_caches(self._user_data_dir)
        self._log("正在启动 Camoufox 浏览器 (无头=%s, 动态并发上限=%d页/平时保活1页, 持久化 Profile=%s)"
                  % (self._headless, self._page_count,
                     self._user_data_dir if self._persistent else "关闭"))
        self._slots = []
        with self._inflight_lock:
            self._inflight.clear()
        self._query_template = None
        self._query_template_passive = False
        self._query_template_updated_at = 0.0
        self._template_needs_refresh = False
        self._next_grow_at = 0.0
        self._last_loop_tick_wall = time.time()
        self._last_loop_tick_mono = time.monotonic()
        self._last_activity_at = time.time()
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
                self._active_driver = driver
                # persistent_context=True: __enter__ yields a BrowserContext, not
                # a Browser. Tabs come from the context and share its profile.
                self._context = driver.__enter__()
                self._playwright = driver
                self._capture_driver_pid(driver)
            except Exception as exc:
                # Never swallow silently: say what broke, then fall back.
                self._log("持久化 Profile 启动失败 (%s: %s)，改用临时 Profile"
                          % (type(exc).__name__, exc))
                try:
                    if driver is not None:
                        self._capture_driver_pid(driver)
                        driver.__exit__(None, None, None)
                except Exception:
                    pass
                self._context = None
                self._playwright = None
                self._active_driver = None
                self._persistent = False
        if not self._persistent:
            driver = Camoufox(headless=self._headless,
                              geoip=False,
                              humanize=True, locale="zh-CN",
                              firefox_user_prefs=mem_prefs,
                              **extra_kwargs)
            self._active_driver = driver
            self._playwright = driver
            self._browser = driver.__enter__()
            self._capture_driver_pid(driver)
            self._context = self._browser.new_context()
        else:
            self._browser = self._context
        if self._context is not None:
            # Cookies live in the persistent profile already; seeding once per
            # boot keeps a refreshed session.json effective without overwriting
            # fresher auto-renewed profile cookies.
            try:
                self._seed_cookies(self._context)
            except Exception as exc:
                self._log("注入 Cookie 失败（继续使用 Profile 内已有登录态）: %s" % exc)
            self._refresh_fp_cookie_cache(self._context)
        self._log("浏览器内核已就绪，正在打开第 1 个标签页")
        first = self._open_slot(0)
        self._slots = [first]
        self.state = "ready"
        self.ready_at = time.time()
        self.last_error = None
        self._ready.set()
        self._log("工作服务已就绪（当前 %d/%d 个标签页，设备身份=%s）"
                  % (len(self._slots), self._page_count,
                     "已获取" if self._query_template else "待获取"))

    def _fail_inflight(self, message: str) -> None:
        with self._inflight_lock:
            pending = list(self._inflight)
            self._inflight.clear()
        for task in pending:
            cancel_ev = task.get("_cancel")
            if cancel_ev is not None:
                cancel_ev.set()
            if not task.get("error"):
                task["error"] = message
            done = task.get("_done")
            if done is not None:
                done.set()

    def _shutdown_browser(self) -> None:
        self._slots = []
        driver = self._playwright or self._active_driver
        self._capture_driver_pid(driver)
        try:
            if self._playwright:
                self._playwright.__exit__(None, None, None)
        except Exception:
            pass
        self._playwright = None
        self._active_driver = None
        self._browser = None
        self._context = None
        with self._pid_lock:
            self._driver_pids.clear()

    def _detect_page_session_expired(self, page, *, ctx=None, nav_status: int | None = None) -> str | None:
        """Detect expired login state from HTTP status, login redirect, or login modal."""
        if nav_status in (401, 403):
            return "页面返回 HTTP %d" % nav_status
        try:
            url = str(page.url or "")
        except Exception:
            url = ""
        if url and re.search(r"/(?:login|signin|passport)|passport\.|accounts\.", url, re.I):
            return "页面已跳转到登录地址 (%s)" % url[:120]
        try:
            dom = page.evaluate("""() => {
              const hasComposer = !!document.querySelector(
                '[data-testid="chat_input_input"], textarea, [contenteditable="true"]'
              );
              const bodyText = (document.body && document.body.innerText || '').slice(0, 800);
              const loginBody = /登录|扫码登录|手机号登录|密码登录/.test(bodyText);
              let loginModal = false;
              for (const dlg of document.querySelectorAll('[role="dialog"], [aria-modal="true"]')) {
                const r = dlg.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) continue;
                const t = (dlg.textContent || '').slice(0, 400);
                if (/扫码登录|手机号登录|验证码登录|请先登录|登录后继续/.test(t)) {
                  loginModal = true;
                  break;
                }
              }
              let headerLoginBtn = false;
              for (const el of document.querySelectorAll('header button, header [role="button"], button, [role="button"]')) {
                const r = el.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0 || r.top > 120) continue;
                const t = (el.textContent || '').trim();
                if (t === '登录' || t === '立即登录') {
                  headerLoginBtn = true;
                  break;
                }
              }
              return {hasComposer, loginBody, loginModal, headerLoginBtn};
            }""")
        except Exception:
            dom = None
        if isinstance(dom, dict):
            if dom.get("loginModal"):
                return "页面弹出登录验证窗口"
            if dom.get("loginBody") and not dom.get("hasComposer"):
                return "页面要求登录且无可用聊天输入框"
            if dom.get("headerLoginBtn") and ctx is not None:
                try:
                    now = time.time()
                    has_auth_cookie = False
                    for c in ctx.cookies(["https://www.doubao.com"]):
                        if c.get("name") in _AUTH_COOKIE_NAMES and str(c.get("value") or "").strip():
                            exp = c.get("expires")
                            if not isinstance(exp, (int, float)) or exp <= 0 or exp > now:
                                has_auth_cookie = True
                                break
                    if not has_auth_cookie:
                        return "浏览器已无有效登录 Cookie 且页面显示登录入口"
                except Exception:
                    pass
        return None

    def _open_slot(self, index: int) -> WorkerPage:
        """Prepare one more tab inside the shared persistent context."""
        ctx = self._context
        if ctx is None:
            raise DoubaoError("浏览器上下文未就绪，无法打开标签页")
        page = None
        if index == 0:
            bound = {id(s.page) for s in self._slots}
            extras_to_close = []
            try:
                for candidate in list(ctx.pages):
                    if id(candidate) in bound:
                        continue
                    try:
                        if candidate.is_closed():
                            continue
                    except Exception:
                        continue
                    if page is None:
                        page = candidate
                        self._log("复用持久化 Profile 中已存在的标签页")
                    else:
                        extras_to_close.append(candidate)
            except Exception as exc:
                self._log("检测现成标签页失败，改为新建: %s" % exc)
            closed_extras = 0
            for extra_page in extras_to_close:
                try:
                    if not extra_page.is_closed():
                        extra_page.close()
                        closed_extras += 1
                except Exception:
                    pass
            if closed_extras:
                self._log("已关闭持久化 Profile 恢复的 %d 个多余历史标签页" % closed_extras)
        if page is None:
            page = ctx.new_page()
        slot = WorkerPage(index, page)
        # All tabs share one context now; keep the attribute for compatibility.
        slot.context = ctx
        self._install_recorder(slot)
        nav_resp = page.goto(DOUBAO_HOME, wait_until="domcontentloaded", timeout=120000)
        nav_status = None
        try:
            nav_status = nav_resp.status if nav_resp is not None else None
        except Exception:
            nav_status = None
        self._wait_for_composer(slot)
        expired_reason = self._detect_page_session_expired(page, ctx=ctx, nav_status=nav_status)
        if expired_reason:
            self._notify_session_expired(expired_reason)
            raise DoubaoError(
                "豆包登录态已失效（%s），请在控制台“账户”页重新提取或导入 Cookie" % expired_reason,
                code="session_expired",
                http_status=401,
            )
        self._dismiss_overlays(slot)
        self._refresh_fp_cookie_cache(ctx)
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
                slot.page.wait_for_timeout(200)
            except Exception:
                time.sleep(0.2)
        # Wait briefly for full load so Doubao's async toolbar pills (对话/项目)
        # finish inserting before UI clicks measure button coordinates.
        load_deadline = time.time() + 3.0
        while time.time() < load_deadline:
            try:
                if slot.page.evaluate("() => document.readyState === 'complete'"):
                    break
            except Exception:
                break
            try:
                slot.page.wait_for_timeout(150)
            except Exception:
                time.sleep(0.15)
        slot.page.wait_for_timeout(random.randint(150, 280))

    def _cookie_seed_marker_path(self) -> str:
        return os.path.join(self._user_data_dir, _COOKIE_SEED_MARKER)

    def _read_cookie_seed_marker(self) -> dict[str, Any]:
        path = self._cookie_seed_marker_path()
        if not os.path.isfile(path):
            return {}
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write_cookie_seed_marker(self, extracted_at: float, account_hash: str) -> None:
        if not self._persistent or not self._user_data_dir:
            return
        path = self._cookie_seed_marker_path()
        tmp = "%s.%d.tmp" % (path, os.getpid())
        payload = {
            "extracted_at": extracted_at,
            "seeded_at": int(time.time()),
            "account_hash": account_hash,
        }
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        except OSError:
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except OSError:
                pass

    @staticmethod
    def _normalize_cookie_expires(raw_exp: Any) -> float | None:
        """Convert optional expires field to Unix seconds (None for session cookie)."""
        if raw_exp is None or raw_exp == "":
            return None
        try:
            val = float(raw_exp)
        except (TypeError, ValueError):
            return None
        if val <= 0:
            return None
        # Handle Chrome WebKit microseconds (> 1e14) or JS milliseconds (> 1e12).
        if val > 1e14:
            val = (val / 1_000_000.0) - 11644473600.0
        elif val > 1e12:
            val = val / 1000.0
        if val <= 0:
            return None
        return val

    @staticmethod
    def _auth_account_hash(cookies_map: dict[str, str]) -> str:
        parts = [
            "%s=%s" % (k, str(cookies_map.get(k) or "").strip())
            for k in _AUTH_COOKIE_NAMES
            if str(cookies_map.get(k) or "").strip()
        ]
        if not parts:
            return ""
        return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]

    def _seed_cookies(self, ctx) -> None:
        if ctx is None:
            return
        now = time.time()
        new_cookies = self._session.get("host_cookies") or []
        sess_cookies_map = self._session.get("cookies") or {}
        session_extracted_at = 0.0
        try:
            session_extracted_at = float(self._session.get("extracted_at") or 0.0)
        except (TypeError, ValueError):
            session_extracted_at = 0.0
        new_account_hash = self._auth_account_hash(sess_cookies_map)

        existing: list[dict] = []
        try:
            existing = ctx.cookies(["https://www.doubao.com"])
        except Exception:
            existing = []

        # Cache live s_v_web_id from existing profile cookies before any mutation.
        existing_device_names: set[str] = set()
        profile_auth: dict[str, str] = {}
        for c in existing:
            cname = str(c.get("name") or "")
            cval = str(c.get("value") or "").strip()
            cexp = c.get("expires")
            is_expired = isinstance(cexp, (int, float)) and cexp > 0 and cexp <= now
            if cname == "s_v_web_id" and cval and not is_expired:
                self._cached_fp_cookie = cval
            if cname in _DEVICE_COOKIE_NAMES and cval and not is_expired:
                existing_device_names.add(cname)
            if cname in _AUTH_COOKIE_NAMES and cval and not is_expired:
                profile_auth[cname] = cval

        profile_has_valid_auth = bool(profile_auth)

        # In persistent profile mode, never overwrite fresher auto-renewed profile
        # cookies with an older session.json on restart.
        if self._persistent and profile_has_valid_auth:
            marker = self._read_cookie_seed_marker()
            last_extracted_at = 0.0
            try:
                last_extracted_at = float(marker.get("extracted_at") or 0.0)
            except (TypeError, ValueError):
                last_extracted_at = 0.0

            if marker:
                marker_hash = str(marker.get("account_hash") or "")
                account_changed_in_file = bool(
                    new_account_hash and marker_hash and new_account_hash != marker_hash
                )
                session_is_newer = (
                    (session_extracted_at > 0.0 and session_extracted_at > last_extracted_at + 1.0)
                    or account_changed_in_file
                )
            else:
                # First run after upgrade (no marker yet): compare against profile
                # cookies.sqlite mtime so an old session.json won't clobber an
                # active profile that Doubao has already refreshed.
                cookies_db = os.path.join(self._user_data_dir, "cookies.sqlite")
                db_mtime = 0.0
                try:
                    if os.path.isfile(cookies_db):
                        db_mtime = os.path.getmtime(cookies_db)
                except OSError:
                    db_mtime = 0.0
                if session_extracted_at <= 0.0:
                    session_is_newer = False
                elif db_mtime > 0.0 and session_extracted_at <= db_mtime - 60.0:
                    session_is_newer = False
                else:
                    session_is_newer = True

            if not session_is_newer:
                if not marker:
                    self._write_cookie_seed_marker(
                        session_extracted_at,
                        new_account_hash or self._auth_account_hash(profile_auth),
                    )
                self._log("持久化 Profile 已存在有效登录态且 session.json 无更新，跳过 Cookie 覆盖以保留自动续期态")
                return

        # Account change check: clear only auth cookies (NEVER wipe device
        # fingerprint cookies such as s_v_web_id / ttwid / msToken).
        new_sid = str(
            sess_cookies_map.get("sessionid")
            or sess_cookies_map.get("sessionid_ss")
            or sess_cookies_map.get("sid_tt")
            or ""
        ).strip()
        old_sid = str(
            profile_auth.get("sessionid")
            or profile_auth.get("sessionid_ss")
            or profile_auth.get("sid_tt")
            or ""
        ).strip()
        if new_sid and old_sid and old_sid != new_sid:
            cleared = False
            try:
                for cname in _AUTH_CLEAR_NAMES:
                    ctx.clear_cookies(name=cname)
                cleared = True
            except TypeError:
                # Older Playwright fallback: preserve non-auth cookies manually.
                preserved = [c for c in existing if c.get("name") not in _AUTH_CLEAR_NAMES]
                try:
                    ctx.clear_cookies()
                    if preserved:
                        ctx.add_cookies(preserved)
                    cleared = True
                except Exception:
                    pass
            except Exception:
                pass
            if cleared:
                self._log("检测到登录账号变化，已仅清理旧账号认证 Cookie（保留设备指纹 Cookie）")

        payload = []
        skipped_expired = 0
        for cookie in new_cookies:
            raw_host = str(cookie.get("host") or cookie.get("domain") or ".doubao.com").strip()
            name = str(cookie.get("name") or "").strip()
            if not name:
                continue
            # Preserve existing unexpired device fingerprint cookies in persistent profile.
            if self._persistent and name in existing_device_names:
                continue
            exp = self._normalize_cookie_expires(
                cookie.get("expires") if "expires" in cookie else cookie.get("expirationDate")
            )
            if exp is not None and exp <= now:
                skipped_expired += 1
                continue
            if "host_only" in cookie:
                host_only = bool(cookie.get("host_only"))
            else:
                host_only = bool(raw_host) and not raw_host.startswith(".")

            c_path = str(cookie.get("path") or "/")
            if not c_path.startswith("/"):
                c_path = "/" + c_path
            same_site = str(cookie.get("sameSite") or "Lax")
            if same_site not in ("Strict", "Lax", "None"):
                same_site = "Lax"

            item: dict[str, Any] = {
                "name": name,
                "value": str(cookie.get("value") or ""),
                "secure": bool(cookie.get("secure", True)),
                "httpOnly": bool(cookie.get("httpOnly", False)),
                "sameSite": same_site,
            }
            if exp is not None:
                item["expires"] = exp

            if host_only:
                # Playwright writes a true host-only cookie only via `url` (without `domain`/`path`).
                clean_host = raw_host.lstrip(".") or "www.doubao.com"
                if c_path == "/":
                    item["url"] = "https://%s" % clean_host
                else:
                    item["url"] = "https://%s%s" % (clean_host, c_path)
            else:
                item["domain"] = raw_host if raw_host.startswith(".") else "." + raw_host
                item["path"] = c_path
            payload.append(item)

        if not payload:
            if skipped_expired:
                self._log("session.json 中 %d 条 Cookie 均已过期，未注入" % skipped_expired)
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
        else:
            extra_note = "（已跳过 %d 条过期 Cookie）" % skipped_expired if skipped_expired else ""
            self._log("已注入 %d 条 Cookie%s" % (injected, extra_note))

        if injected > 0:
            self._write_cookie_seed_marker(session_extracted_at, new_account_hash)

    def _dismiss_overlays(self, slot: WorkerPage | None = None) -> None:
        """Close stray popovers/dialogs safely via Escape or close button (never removeChild)."""
        slot_obj = slot or (self._slots[0] if self._slots else None)
        target = slot_obj.page if slot_obj is not None else None
        if target is None:
            return
        try:
            has_overlay = bool(target.evaluate("""() => {
              const vis = el => {
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
              };
              const nodes = document.querySelectorAll(
                '[role="dialog"], [aria-modal="true"], [data-radix-popper-content-wrapper]'
              );
              for (const el of nodes) {
                if (vis(el)) return true;
              }
              return false;
            }"""))
        except Exception:
            return
        if not has_overlay:
            return
        try:
            target.keyboard.press("Escape")
            target.wait_for_timeout(150)
        except Exception:
            pass
        try:
            target.evaluate("""() => {
              const vis = el => {
                if (!el || el.disabled) return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
              };
              for (const dlg of document.querySelectorAll('[role="dialog"], [aria-modal="true"]')) {
                if (!vis(dlg)) continue;
                const closeBtn = dlg.querySelector(
                  'button[aria-label*="关闭"], button[aria-label*="Close" i], ' +
                  'button[data-testid*="close"], [role="button"][aria-label*="关闭"]'
                );
                if (vis(closeBtn)) {
                  closeBtn.click();
                  continue;
                }
                for (const btn of dlg.querySelectorAll('button, [role="button"]')) {
                  if (!vis(btn)) continue;
                  const t = (btn.textContent || '').trim();
                  if (t === '×' || t === '✕' || t === '关闭' || t === '我知道了' || t === '跳过' || t === '暂不') {
                    btn.click();
                    break;
                  }
                }
              }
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

    def _refresh_fp_cookie_cache(self, ctx=None) -> str:
        """Refresh cached s_v_web_id outside Playwright event callbacks."""
        if ctx is not None:
            try:
                for c in ctx.cookies(["https://www.doubao.com"]):
                    if c.get("name") == "s_v_web_id" and c.get("value"):
                        self._cached_fp_cookie = str(c["value"]).strip()
                        return self._cached_fp_cookie
            except Exception:
                pass
        if not self._cached_fp_cookie:
            self._cached_fp_cookie = str(
                (self._session.get("cookies") or {}).get("s_v_web_id") or ""
            ).strip()
        return self._cached_fp_cookie

    def _get_fp_cookie(self, ctx=None) -> str:
        """Return cached `s_v_web_id` (`fp`) without synchronous ctx.cookies() re-entry."""
        if self._cached_fp_cookie:
            return self._cached_fp_cookie
        return str((self._session.get("cookies") or {}).get("s_v_web_id") or "").strip()

    def _install_recorder(self, slot: WorkerPage) -> None:
        """Record the query string, bot_id, and dispatch/failure state of completion requests."""

        def on_request(req):
            url = req.url or ""
            is_completion = "/chat/completion" in url and (
                req.method == "POST" or bool(req.post_data)
            )
            if not is_completion:
                # Passively harvest core device identity from Doubao's boot API
                # requests (which carry device_id/web_id/tea_uuid/version_code)
                # combined with the cached s_v_web_id cookie (= fp), so cold starts
                # do not need a synthetic warmup turn.
                if (not slot.query_template or slot.query_template_passive) and "www.doubao.com/" in url:
                    sp = urlsplit(url)
                    if "device_id=" in sp.query and "version_code=" in sp.query:
                        raw_params = {k: v[0] for k, v in parse_qs(sp.query).items()}
                        if raw_params.get("fp"):
                            self._cached_fp_cookie = raw_params["fp"]
                        fp_val = raw_params.get("fp") or self._get_fp_cookie()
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
                                self._query_template_updated_at = time.time()
                return
            slot.request_dispatched_at = time.time()
            slot.last_request_failed = ""
            sp = urlsplit(url)
            params = {k: v[0] for k, v in parse_qs(sp.query).items() if k != "a_bogus"}
            if "device_id" in params and "fp" in params:
                self._cached_fp_cookie = params["fp"]
                slot.query_template = params
                slot.query_template_passive = False
                if params.get("web_tab_id"):
                    slot.web_tab_id = params["web_tab_id"]
                self._query_template = params
                self._query_template_passive = False
                self._query_template_updated_at = time.time()
                self._template_needs_refresh = False
            bid = _bot_id_from_body(req.post_data or "")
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

        def on_request_finished(req):
            if "/chat/completion" in (req.url or ""):
                slot.finished_req_ids.add(id(req))
                slot.finished_reqs.append(req)

        def on_request_failed(req):
            if "/chat/completion" in (req.url or ""):
                slot.finished_req_ids.add(id(req))
                slot.failed_req_ids.add(id(req))
                slot.finished_reqs.append(req)
                failure = ""
                try:
                    failure = str(req.failure or "")
                except Exception:
                    failure = "unknown"
                slot.last_request_failed = failure or "requestfailed"

        def on_route(route):
            try:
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
            except Exception as exc:
                self._log("标签页 %d 路由拦截回调异常，已兜底放行: %s" % (slot.index + 1, exc))
                try:
                    route.continue_()
                except Exception:
                    pass

        slot.page.on("request", on_request)
        slot.page.on("response", on_response)
        slot.page.on("requestfinished", on_request_finished)
        slot.page.on("requestfailed", on_request_failed)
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
            target.turns_since_recycle += 1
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
        self._slots = [s for s in self._slots if s is not slot]
        if self._context is None:
            raise exc
        if idx > 0 and self._slots:
            self._log(
                "检测到副标签页 %d 已关闭或断开 (%s)，已从池中移除（下次并发时按需重建）"
                % (idx + 1, type(exc).__name__)
            )
            # Probe primary tab liveness right away so a whole-browser crash
            # triggers immediate recovery instead of waiting for the next request.
            primary = next((s for s in self._slots if s.index == 0), self._slots[0])
            primary_dead_exc: BaseException | None = None
            if self._page_is_closed(primary):
                primary_dead_exc = RuntimeError("TargetClosedError: primary tab closed")
            else:
                try:
                    primary.page.evaluate("() => 1")
                except Exception as probe_exc:
                    primary_dead_exc = probe_exc
            if primary_dead_exc is not None:
                self._log("副标签页异常后探活主标签页失败 (%s)，立即触发恢复" % type(primary_dead_exc).__name__)
                if primary.busy:
                    raise primary_dead_exc from exc
                self._recover_dead_slot(primary, primary_dead_exc)
            return
        self._log("检测到标签页 %d 已关闭或断开 (%s)，正在尝试重建…" % (idx + 1, type(exc).__name__))
        try:
            replacement = self._open_slot(idx)
            self._slots = sorted([*self._slots, replacement], key=lambda s: s.index)
            self._log("标签页 %d 重建完成" % (idx + 1))
        except Exception as reopen_exc:
            self._log("浏览器上下文已失效，触发自动重启恢复: %s" % reopen_exc)
            raise reopen_exc from exc

    def _close_extra_slot(self, slot: WorkerPage, idle_for: float) -> None:
        """Close an idle extra on-demand tab to reclaim browser memory."""
        self._slots = [s for s in self._slots if s is not slot]
        try:
            if not slot.page.is_closed():
                slot.page.close()
        except Exception:
            pass
        self._log(
            "副标签页 %d 已空闲 %.0f 秒，已自动关闭回收内存（当前保活 %d/%d 页）"
            % (slot.index + 1, idle_for, len(self._slots), self._page_count)
        )

    def _recycle_primary_slot(self, slot: WorkerPage, now_ts: float) -> None:
        """Lightweight reload of idle primary tab to reclaim long-lived SPA memory."""
        age_h = max(0.0, (now_ts - slot.last_recycled_at) / 3600.0)
        self._log(
            "主标签页已服务 %d 轮 / 运行 %.1f 小时，正在空闲轻量重载以回收页面内存"
            % (slot.turns_since_recycle, age_h)
        )
        try:
            self._goto_new_chat(slot)
            slot.turns_since_recycle = 0
            slot.last_recycled_at = time.time()
            slot.work_mode = False
            slot.effort = None
            slot.reset_ui_thread()
            slot.reset_fetch_thread()
            if self._context is not None:
                self._refresh_fp_cookie_cache(self._context)
        except Exception as exc:
            if _is_target_closed_error(exc):
                self._recover_dead_slot(slot, exc)
                return
            self._log("主标签页空闲重载失败（10 分钟后重试）: %s" % exc)
            slot.last_recycled_at = time.time() - PRIMARY_TAB_RECYCLE_SECONDS + 600.0

    def _drain_queue_on_cooldown(self, remaining_s: float, reason: str) -> None:
        """Fail all currently queued tasks immediately with HTTP 429 during cooldown."""
        cd_msg = (
            "触发豆包风控保护冷却中（剩余 %.0f 秒）：%s。排队请求已拦截，未提交给豆包。"
            % (remaining_s, reason or "请求过于频繁")
        )
        drained = 0
        with self._queue_lock:
            while self._queue:
                cand_task, cand_done = self._queue.pop(0)
                cancel_ev = cand_task.get("_cancel")
                if cancel_ev is not None and cancel_ev.is_set():
                    cand_task["error"] = "请求已取消"
                    cand_task["error_code"] = "cancelled"
                else:
                    cand_task["error"] = cd_msg
                    cand_task["error_code"] = "cooldown_active"
                    cand_task["error_http_status"] = 429
                    cand_task["risk_control"] = False
                cand_done.set()
                drained += 1
        if drained:
            self._log("冷却期生效（剩余 %.0fs），已拦截 %d 个排队任务不再派发给豆包" % (remaining_s, drained))

    def _has_live_queued_task(self) -> bool:
        """Drop cancelled tasks at queue head and report if a live task is waiting."""
        with self._queue_lock:
            while self._queue:
                cand_task, cand_done = self._queue[0]
                cancel_ev = cand_task.get("_cancel")
                if cancel_ev is not None and cancel_ev.is_set():
                    self._queue.pop(0)
                    cand_task["error"] = "请求已取消"
                    cand_task["error_code"] = "cancelled"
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
            # Detect host sleep/clock jump (>300s tick gap) or long idle (>30min)
            # and invalidate stale query_template before next fetch attempt.
            now_wall = time.time()
            now_mono = time.monotonic()
            wall_gap = now_wall - self._last_loop_tick_wall
            mono_gap = now_mono - self._last_loop_tick_mono
            self._last_loop_tick_wall = now_wall
            self._last_loop_tick_mono = now_mono
            if wall_gap > SLEEP_JUMP_SECONDS or mono_gap > SLEEP_JUMP_SECONDS:
                self._invalidate_query_templates(
                    "检测到系统休眠或时间跳跃（%.0f 秒），已令旧设备请求模板失效"
                    % max(wall_gap, mono_gap)
                )
            elif (
                self._query_template is not None
                and not self._inflight
                and (now_wall - self._last_activity_at) > TEMPLATE_IDLE_EXPIRE_SECONDS
            ):
                self._invalidate_query_templates(
                    "检测到页面长空闲超过 %.0f 分钟，已令旧设备请求模板失效"
                    % ((now_wall - self._last_activity_at) / 60.0)
                )

            # Prune any idle tab whose underlying Playwright page died unexpectedly.
            for slot in list(self._slots):
                if not slot.busy and self._page_is_closed(slot):
                    self._recover_dead_slot(slot, RuntimeError("TargetClosedError: tab closed while idle"))

            # Reap idle extra tabs (index > 0) after EXTRA_TAB_IDLE_SECONDS so memory
            # drops back to 1 warm tab between bursts while keeping tab #1 instant.
            has_queued = self._has_live_queued_task()
            if len(self._slots) > 1 and not has_queued:
                now_ts = time.time()
                for extra in list(self._slots):
                    if len(self._slots) <= 1:
                        break
                    if extra.index == 0 or extra.busy:
                        continue
                    idle_for = now_ts - extra.last_used_at
                    if idle_for >= EXTRA_TAB_IDLE_SECONDS:
                        self._close_extra_slot(extra, idle_for)

            # Lightweight memory recycle for idle primary tab after 50 turns or 6h.
            if not has_queued and not self._inflight and self._slots:
                primary = next((s for s in self._slots if s.index == 0), None)
                if primary is not None and not primary.busy:
                    now_ts = time.time()
                    if (
                        primary.turns_since_recycle >= PRIMARY_TAB_RECYCLE_TURNS
                        or (now_ts - primary.last_recycled_at) >= PRIMARY_TAB_RECYCLE_SECONDS
                    ):
                        self._recycle_primary_slot(primary, now_ts)

            # Intercept queued tasks immediately if cooldown is active (never dispatch to Doubao).
            if has_queued:
                cd_active, cd_rem, cd_reason = self._check_cooldown()
                if cd_active:
                    self._drain_queue_on_cooldown(cd_rem, cd_reason)
                    has_queued = False

            # Admit queued work onto idle tabs; open extra tabs strictly on demand
            # when all existing tabs are busy and concurrent requests are queued.
            while has_queued and not self._stop.is_set():
                cd_active, cd_rem, cd_reason = self._check_cooldown()
                if cd_active:
                    self._drain_queue_on_cooldown(cd_rem, cd_reason)
                    break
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
                        self._slots = sorted([*self._slots, new_slot], key=lambda s: s.index)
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
                            cand_task["error_code"] = "cancelled"
                            cand_done.set()
                            continue
                        task, done = cand_task, cand_done
                        break
                if task is None:
                    break
                # Re-check cooldown right before dispatching this popped task.
                cd_active, cd_rem, cd_reason = self._check_cooldown()
                if cd_active:
                    task["error"] = (
                        "触发豆包风控保护冷却中（剩余 %.0f 秒）：%s。排队请求已拦截，未提交给豆包。"
                        % (cd_rem, cd_reason or "请求过于频繁")
                    )
                    task["error_code"] = "cooldown_active"
                    task["error_http_status"] = 429
                    task["risk_control"] = False
                    done.set()
                    self._drain_queue_on_cooldown(cd_rem, cd_reason)
                    break
                slot = self._pick_idle_slot(idle, task)
                slot.busy = True
                slot.active_task_id = task["id"]
                slot.active_model = ("work" if task.get("work")
                                     else (task.get("image_model") or "chat"))
                slot.active_started = time.time()
                self._last_activity_at = slot.active_started
                try:
                    self._begin_turn(slot, task)
                    task["_slot"] = slot
                    task["_done"] = done
                    with self._inflight_lock:
                        self._inflight.append(task)
                except DoubaoError as exc:
                    self._release_slot(slot)
                    task["error"] = str(exc)
                    task["error_code"] = exc.code
                    task["error_http_status"] = exc.http_status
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

            with self._inflight_lock:
                inflight_batch = list(self._inflight)
            if not inflight_batch:
                time.sleep(0.05)
                continue

            # Advance every in-flight turn one step.
            for task in inflight_batch:
                slot = task["_slot"]
                fatal_exc: BaseException | None = None
                try:
                    finished = self._poll_turn(slot, task)
                except DoubaoError as exc:
                    finished = True
                    task["error"] = str(exc)
                    task["error_code"] = exc.code
                    task["error_http_status"] = exc.http_status
                    task["risk_control"] = exc.risk_control
                    task["error_transport"] = exc.transport
                    task["error_decision"] = exc.decision
                except Exception as exc:  # noqa: BLE001
                    finished = True
                    task["error"] = "%s: %s" % (type(exc).__name__, exc)
                    if _is_target_closed_error(exc):
                        fatal_exc = exc
                if finished:
                    self._last_activity_at = time.time()
                    if task.get("error"):
                        if task.get("_mode") == "ui":
                            slot.reset_ui_thread()
                        elif task.get("_mode") == "fetch" and task.get("_reused_fetch"):
                            slot.reset_fetch_thread()
                    with self._inflight_lock:
                        try:
                            self._inflight.remove(task)
                        except ValueError:
                            pass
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
        slot.responses.clear()
        slot.fallback_responses.clear()
        slot.finished_req_ids.clear()
        slot.failed_req_ids.clear()
        slot.finished_reqs.clear()
        slot.request_dispatched_at = 0.0
        slot.last_request_failed = ""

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
        # Recently tripped 710022004 on fetch (memory or persisted): stay on UI.
        if self._fetch_blocked_remaining() > 0.0:
            return "ui"
        if slot.query_template or self._query_template:
            return "fetch"
        return "ui"

    def _refresh_query_template(self, slot: WorkerPage, task: dict) -> None:
        """Reload page to mint a fresh query_template after long idle or sleep jump."""
        self._check_cancelled(task, transport="fetch")
        self._log("标签页 %d 正在刷新页面以重建最新设备请求模板…" % (slot.index + 1))
        self._goto_new_chat(slot)
        slot.reset_fetch_thread()
        slot.reset_ui_thread()
        slot.work_mode = False
        slot.effort = None
        if self._context is not None:
            self._refresh_fp_cookie_cache(self._context)
        self._wait_until(
            slot,
            lambda: bool(slot.query_template or self._query_template),
            timeout_s=2.5,
            interval_ms=150,
            cancel_ev=task.get("_cancel"),
        )
        self._template_needs_refresh = False

    def _begin_turn(self, slot: WorkerPage, task: dict) -> None:
        self._check_cancelled(task, transport="ui")
        if (
            self._template_needs_refresh
            and self.transport in ("auto", "fetch")
            and not task.get("work")
            and self._fetch_blocked_remaining() <= 0.0
        ):
            self._refresh_query_template(slot, task)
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
        self._check_cancelled(task, transport="fetch")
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

        self._check_cancelled(task, transport="fetch")
        req_id = "req_" + uuid.uuid4().hex[:12]
        timeout_ms = int((task["timeout"] + GRACE_SECONDS) * 1000)
        slot.page.evaluate(START_FETCH_JS, {
            "url": url,
            "body": body,
            "timeoutMs": timeout_ms,
            "reqId": req_id,
        })
        slot.turns += 1
        slot.turns_since_recycle += 1
        task["_req_id"] = req_id
        task["_offset"] = 0
        task["_sse_buf"] = ""
        task["_sse_scan_pos"] = 0
        task["_stream_source"] = None
        task["_stream_blocks"] = {}
        task["_delta_acc"] = ""
        task["_emitted_text"] = ""
        task["_started"] = time.time()

    def _emit_events_delta(self, task: dict, events: list[dict]) -> None:
        """Emit incremental text deltas without duplicating CHUNK_DELTA and content_block."""
        cb = task.get("on_delta")
        if cb is None:
            return
        blocks_by_id: dict[str, str] = task.setdefault("_stream_blocks", {})
        for ev in events:
            blocks, deltas, _ = _event_text_pieces(ev)
            if deltas:
                src = task.get("_stream_source")
                for piece in deltas:
                    if not piece:
                        continue
                    delta_acc = task.get("_delta_acc", "") + piece
                    task["_delta_acc"] = delta_acc
                    if src is None or src == "delta":
                        task["_stream_source"] = "delta"
                        src = "delta"
                        task["_emitted_text"] = task.get("_emitted_text", "") + piece
                        try:
                            cb(piece)
                        except Exception:
                            pass
                    elif src == "block":
                        # Already emitted earlier text from content_block: absorb any
                        # overlapping prefix and only emit strictly unseen suffix.
                        emitted = task.get("_emitted_text", "")
                        if emitted.startswith(delta_acc):
                            continue
                        if delta_acc.startswith(emitted):
                            new_part = delta_acc[len(emitted):]
                            task["_emitted_text"] = delta_acc
                            task["_stream_source"] = "delta"
                            src = "delta"
                            if new_part:
                                try:
                                    cb(new_part)
                                except Exception:
                                    pass
            elif blocks:
                if task.get("_stream_source") == "delta":
                    # Single-source invariant: never mirror content_block once CHUNK_DELTA owns stream.
                    continue
                for bid, piece, op in blocks:
                    _apply_block_piece(blocks_by_id, bid, piece, op)
                rendered = _join_blocks(blocks_by_id)
                prev = task.get("_emitted_text", "")
                if len(rendered) > len(prev) and rendered.startswith(prev):
                    new_part = rendered[len(prev):]
                    task["_emitted_text"] = rendered
                    task["_stream_source"] = "block"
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
            raise DoubaoError("客户端已取消请求", code="cancelled", transport="fetch")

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

        http_status = int(state.get("status") or 0)
        state_err = str(state.get("error") or "")
        if http_status in (401, 403) or state_err.startswith(("HTTP 401", "HTTP 403")):
            reason = state_err or ("HTTP %d" % http_status)
            self._notify_session_expired(reason)
            raise DoubaoError(
                "豆包登录态已失效 (%s)，请重新提取或导入 Cookie" % reason,
                code="session_expired",
                http_status=401,
                transport="fetch",
            )
        if http_status == 429 or state_err.startswith("HTTP 429"):
            err_detail = state_err or "HTTP 429 Too Many Requests"
            raise DoubaoError(
                "豆包上游返回 HTTP 429 限流: %s" % err_detail,
                code=429,
                risk_control=True,
                http_status=429,
                transport="fetch",
            )

        raw = task["_sse_buf"]
        if state_err and not raw.strip():
            if self._can_fallback_to_ui(task):
                self._fallback_to_ui(slot, task, state_err)
                return False
            raise DoubaoError("页面内请求失败: %s" % state_err, transport="fetch")

        events = parse_sse(raw)
        err = find_error(events)
        if err:
            err_text = _format_upstream_error(err)
            if _is_auth_error(err):
                self._notify_session_expired(err_text)
                raise DoubaoError(
                    "豆包登录态已失效: %s" % err_text,
                    code="session_expired",
                    http_status=401,
                    transport="fetch",
                    decision=err.get("decision"),
                )
            risk = _is_risk_error(err)
            # Risk control on the guarded endpoint: record exponential/persisted
            # backoff and let the official front end send the request instead.
            if err.get("code") == 710022004:
                bypass_s = self._record_fetch_risk(err_text)
                if self._can_fallback_to_ui(task):
                    self._log(
                        "[WARN] slot=%d fetch 通道风控异常 710022004，已切换 UI 重试并退避 %.0f 分钟 (%s)"
                        % (slot.index + 1, bypass_s / 60.0, err_text)
                    )
                    self._fallback_to_ui(slot, task, err_text, log_fallback=False)
                    return False
                raise DoubaoError(err_text, code=err["code"], risk_control=True,
                                  transport="fetch", decision=err.get("decision"))
            # Parameter mismatch (e.g. 710020202) in auto mode can safely retry via UI.
            if not risk and err.get("code") == 710020202 and self._can_fallback_to_ui(task):
                self._fallback_to_ui(slot, task, err_text)
                return False
            raise DoubaoError(err_text, code=err["code"], risk_control=risk,
                              transport="fetch", decision=err.get("decision"))

        # Clean fetch turn: reset in-memory fetch risk backoff ladder.
        self._fetch_risk_hits = 0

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

    def _fallback_to_ui(self, slot: WorkerPage, task: dict, reason: str,
                        *, log_fallback: bool = True) -> None:
        self._check_cancelled(task, transport="ui")
        if log_fallback:
            self._log("标签页 %d fetch 通道异常 (%s)，自动切换为网页输入重试" % (slot.index + 1, reason))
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

    @staticmethod
    def _check_cancelled(task: dict, transport: str = "ui") -> None:
        cancel_ev = task.get("_cancel")
        if cancel_ev is not None and cancel_ev.is_set():
            raise DoubaoError("客户端已取消请求", code="cancelled", transport=transport)

    @staticmethod
    def _wait_until(slot: WorkerPage, predicate: Callable[[], Any],
                    timeout_s: float = 2.0, interval_ms: int = 120,
                    cancel_ev: threading.Event | None = None) -> Any:
        """Poll predicate at short intervals until truthy or timeout_s expires."""
        deadline = time.time() + timeout_s
        val = None
        while True:
            if cancel_ev is not None and cancel_ev.is_set():
                raise DoubaoError("客户端已取消请求", code="cancelled", transport="ui")
            try:
                val = predicate()
            except Exception:
                val = None
            if val:
                return val
            if time.time() >= deadline:
                return val
            try:
                slot.page.wait_for_timeout(interval_ms)
            except Exception:
                time.sleep(interval_ms / 1000.0)

    @staticmethod
    def _ratio_matches(cur: str, want: str) -> bool:
        """True when the composer's current ratio label already matches target without transparent bg."""
        norm = " ".join((cur or "").split()).strip()
        if not norm or "透明背景" in norm:
            return False
        if want == "auto":
            return ("自动比例" in norm) or (norm == "自动") or norm.startswith(("自动 ", "自动·"))
        return bool(re.search(r"(?<![0-9])%s(?![0-9])" % re.escape(want), norm))

    def _pick_work_tab(self, slot: WorkerPage,
                       cancel_ev: threading.Event | None = None) -> None:
        """Switch the composer to 工作模式, verifying it actually took effect."""
        if self._work_tab_active(slot):
            slot.work_mode = True
            return

        if not self._has_mode_switch(slot):
            self._goto_new_chat(slot)

        if cancel_ev is not None and cancel_ev.is_set():
            raise DoubaoError("客户端已取消请求", code="cancelled", transport="ui")

        box = slot.page.evaluate("""() => {
          const inExcluded = el => !!el.closest(
            'aside, nav, [data-testid*="sidebar"], [data-testid*="sider"], ' +
            '[data-testid*="receive_message"], [data-testid*="send_message"], ' +
            '[data-testid*="message_list"], [data-testid*="message_content"]'
          );
          const vis = el => {
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0 && r.height <= 64;
          };
          const primary = [];
          for (const el of document.querySelectorAll('button, [role="button"], [role="tab"]')) {
            if (inExcluded(el) || !vis(el)) continue;
            if ((el.textContent || '').trim() === '工作') {
              const r = el.getBoundingClientRect();
              primary.push({x: r.x + r.width / 2, y: r.y + r.height / 2});
            }
          }
          if (primary.length) return primary[primary.length - 1];
          const fallback = [];
          for (const el of document.querySelectorAll('header div, header span, [role="tablist"] div, [role="tablist"] span, div, span')) {
            if (el.children.length > 2 || inExcluded(el) || !vis(el)) continue;
            if ((el.textContent || '').trim() !== '工作') continue;
            const r = el.getBoundingClientRect();
            if (r.top <= 160) {
              fallback.push({x: r.x + r.width / 2, y: r.y + r.height / 2});
            }
          }
          return fallback.length ? fallback[fallback.length - 1] : null;
        }""")
        if not box:
            raise DoubaoError("未找到“工作”标签，已拒绝发送（避免误扣每日免费生图额度）")

        slot.page.mouse.click(box["x"], box["y"])
        activated = bool(self._wait_until(
            slot,
            lambda: self._work_tab_active(slot),
            timeout_s=4.5,
            interval_ms=180,
            cancel_ev=cancel_ev,
        ))
        if not activated:
            raise DoubaoError("无法确认“工作模式”已激活，已拒绝发送")
        slot.work_mode = True

    def _has_mode_switch(self, slot: WorkerPage) -> bool:
        try:
            return bool(slot.page.evaluate("""() => {
              const inExcluded = el => !!el.closest(
                'aside, nav, [data-testid*="sidebar"], [data-testid*="sider"], ' +
                '[data-testid*="receive_message"], [data-testid*="send_message"], ' +
                '[data-testid*="message_list"], [data-testid*="message_content"]'
              );
              for (const el of document.querySelectorAll('button, [role="button"], [role="tab"], header div, header span')) {
                if (el.children.length > 2 || inExcluded(el)) continue;
                if ((el.textContent || '').trim() === '工作') {
                  const r = el.getBoundingClientRect();
                  if (r.width > 0 && r.height > 0 && r.height <= 64) return true;
                }
              }
              return false;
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
        slot.page.wait_for_timeout(180)
        slot.seen_image_keys.clear()

    def _click_exact_button(self, slot: WorkerPage, labels: list[str],
                            max_children: int = 2) -> bool:
        try:
            box = slot.page.evaluate("""({labels, maxChildren}) => {
              const wanted = new Set(labels);
              const inMsg = el => !!el.closest(
                '[data-testid*="receive_message"], [data-testid*="send_message"], ' +
                '[data-testid*="message_list"], [data-testid*="message_content"]'
              );
              const matches = [];
              for (const el of document.querySelectorAll('button, [role="button"], [role="tab"], a, header div, header span, nav div, nav span')) {
                if (el.children.length > maxChildren || inMsg(el)) continue;
                const t = (el.textContent || '').trim();
                if (!wanted.has(t)) continue;
                const r = el.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0 || r.height > 64) continue;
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

    def _ensure_chat_tab(self, slot: WorkerPage,
                         cancel_ev: threading.Event | None = None) -> None:
        """Guarantee the tab is on normal chat mode (never Work mode) for free requests."""
        if not self._work_tab_active(slot):
            slot.work_mode = False
            return

        self._log("标签页 %d 检测到处于工作模式，正在切回普通对话模式（防止免费生图误扣积分）"
                  % (slot.index + 1))
        if self._click_exact_button(slot, ["对话", "新对话"], max_children=3):
            self._wait_until(
                slot,
                lambda: not self._work_tab_active(slot),
                timeout_s=2.5,
                interval_ms=150,
                cancel_ev=cancel_ev,
            )
            self._dismiss_overlays(slot)
        if self._work_tab_active(slot):
            self._goto_new_chat(slot)
        if self._work_tab_active(slot):
            if self._click_exact_button(slot, ["对话"], max_children=2):
                self._wait_until(
                    slot,
                    lambda: not self._work_tab_active(slot),
                    timeout_s=2.5,
                    interval_ms=150,
                    cancel_ev=cancel_ev,
                )
                self._dismiss_overlays(slot)
        if self._work_tab_active(slot):
            raise DoubaoError("无法退出豆包“工作模式”，已拒绝发送（避免免费渠道误扣积分）")
        slot.work_mode = False

    def _start_new_thread(self, slot: WorkerPage, *, work: bool = False,
                          cancel_ev: threading.Event | None = None) -> None:
        """Start a fresh conversation in the requested surface (chat vs work)."""
        wanted = ["新工作任务"] if work else ["新对话"]
        prev_url = ""
        try:
            prev_url = str(slot.page.url or "")
        except Exception:
            prev_url = ""
        clicked = False
        try:
            clicked = bool(slot.page.evaluate("""(wanted) => {
              const inMsg = el => !!el.closest(
                '[data-testid*="receive_message"], [data-testid*="send_message"], ' +
                '[data-testid*="message_list"], [data-testid*="message_content"]'
              );
              for (const el of document.querySelectorAll('button, [role="button"], a, nav div, aside div, header div')) {
                if (el.children.length > 3 || inMsg(el)) continue;
                const t = (el.textContent || '').trim();
                if (!wanted.includes(t)) continue;
                const r = el.getBoundingClientRect();
                if (!r.width || !r.height || r.height > 64) continue;
                el.click();
                return true;
              }
              return false;
            }""", wanted))
        except Exception:
            clicked = False

        if clicked:
            def _thread_reset_ready() -> bool:
                try:
                    return bool(slot.page.evaluate("""(prevUrl) => {
                      const hasComp = !!document.querySelector(
                        '[data-testid="chat_input_input"], textarea, [contenteditable="true"]'
                      );
                      if (!hasComp) return false;
                      if (location.href !== prevUrl) return true;
                      const msgs = document.querySelectorAll('[data-testid="receive_message"], [data-testid="send_message"]');
                      return msgs.length === 0;
                    }""", prev_url))
                except Exception:
                    return False

            self._wait_until(slot, _thread_reset_ready, timeout_s=2.4, interval_ms=140, cancel_ev=cancel_ev)
            self._dismiss_overlays(slot)
            slot.page.wait_for_timeout(160)
        else:
            self._goto_new_chat(slot)
        slot.work_mode = self._work_tab_active(slot)
        slot.thread_turns = 0
        slot.thread_kind = None
        slot.seen_image_keys.clear()

    def _work_tab_active(self, slot: WorkerPage) -> bool:
        """Detect Work mode strictly within top mode bar and composer action bar.

        Never scans full page ``document.querySelectorAll('*')`` so sidebar
        conversation history titles or chat bubbles mentioning DeepSeek/GLM/
        Kimi/Qwen can never cause false positives.
        """
        try:
            return bool(slot.page.evaluate("""() => {
              const vis = el => {
                if (!el) return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0 && r.height <= 64;
              };
              const inExcluded = el => !!el.closest(
                'aside, nav, [data-testid*="sidebar"], [data-testid*="sider"], ' +
                '[data-testid*="history"], [data-testid*="conv_list"], ' +
                '[data-testid*="receive_message"], [data-testid*="send_message"], ' +
                '[data-testid*="message_list"], [data-testid*="message_content"]'
              );
              const modelRe = /^(?:DeepSeek|GLM|Kimi|Qwen)(?:[\\s\\-V0-9.]|$)/i;

              // 1. Collect scoped containers: composer action bar + top header/mode bar.
              const scopes = [];
              const comp = document.querySelector(
                '[data-testid="chat_input"], [data-testid="chat_input_input"], textarea, [contenteditable="true"]'
              );
              if (comp) {
                let root = comp;
                for (let i = 0; i < 6 && root.parentElement; i++) {
                  const p = root.parentElement;
                  if (p.tagName === 'BODY' || p.tagName === 'MAIN') break;
                  root = p;
                }
                scopes.push(root);
              }
              for (const hdr of document.querySelectorAll(
                'header, [role="tablist"], [data-testid*="header"], [data-testid*="top_bar"], [data-testid*="mode_switch"]'
              )) {
                if (!inExcluded(hdr)) scopes.push(hdr);
              }

              // Check interactive model chips / active "工作" tab inside scoped bars.
              const checked = new Set();
              const scanNode = el => {
                if (!el || checked.has(el) || inExcluded(el) || !vis(el)) return false;
                checked.add(el);
                if (el.children.length > 4) return false;
                const t = (el.textContent || '').trim().replace(/\\s+/g, ' ');
                if (!t || t.length > 48) return false;
                if (modelRe.test(t)) return true;
                if (t === '工作') {
                  const active = (
                    el.getAttribute('aria-selected') === 'true' ||
                    el.getAttribute('aria-pressed') === 'true' ||
                    el.getAttribute('data-state') === 'active' ||
                    el.getAttribute('data-active') === 'true'
                  );
                  if (active) return true;
                }
                return false;
              };

              for (const scope of scopes) {
                for (const el of scope.querySelectorAll(
                  'button, [role="button"], [role="tab"], [data-testid*="model"], [data-input-engine-actionbar-control-key]'
                )) {
                  if (scanNode(el)) return true;
                }
              }

              // 2. Also check compact top-header buttons (y < 96px) outside sidebar/messages.
              for (const el of document.querySelectorAll('button, [role="button"], [role="tab"]')) {
                if (inExcluded(el) || !vis(el)) continue;
                const r = el.getBoundingClientRect();
                if (r.top >= 96) continue;
                if (scanNode(el)) return true;
              }
              return false;
            }"""))
        except Exception:
            return False

    def _set_effort(self, slot: WorkerPage, level: str,
                    cancel_ev: threading.Event | None = None) -> None:
        label = {"low": "低", "medium": "中", "high": "高", "extra_high": "极高", "max": "最高"}.get(level)
        if not label:
            return
        try:
            chip = slot.page.evaluate("""() => {
              const vis = el => {
                if (!el) return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0 && r.height <= 64;
              };
              const inExcluded = el => !!el.closest(
                'aside, nav, [data-testid*="sidebar"], [data-testid*="sider"], ' +
                '[data-testid*="receive_message"], [data-testid*="send_message"], ' +
                '[data-testid*="message_list"], [data-testid*="message_content"]'
              );
              const modelRe = /^(?:DeepSeek|GLM|Kimi|Qwen|Doubao|豆包)(?:[\\s\\-V0-9.]|$)/i;
              const comp = document.querySelector(
                '[data-testid="chat_input"], [data-testid="chat_input_input"], textarea, [contenteditable="true"]'
              );
              const scopes = [];
              if (comp) {
                let root = comp;
                for (let i = 0; i < 6 && root.parentElement; i++) {
                  const p = root.parentElement;
                  if (p.tagName === 'BODY' || p.tagName === 'MAIN') break;
                  root = p;
                }
                scopes.push(root);
              }
              for (const hdr of document.querySelectorAll('header, [role="tablist"], [data-testid*="header"]')) {
                if (!inExcluded(hdr)) scopes.push(hdr);
              }
              const hits = [];
              for (const scope of scopes) {
                for (const el of scope.querySelectorAll('button, [role="button"], [data-testid*="model"]')) {
                  if (inExcluded(el) || !vis(el) || el.children.length > 4) continue;
                  const t = (el.textContent || '').trim().replace(/\\s+/g, ' ');
                  if (!t || t.length > 48 || !modelRe.test(t)) continue;
                  const r = el.getBoundingClientRect();
                  hits.push({x: r.x + r.width / 2, y: r.y + r.height / 2});
                }
              }
              return hits.length ? hits[hits.length - 1] : null;
            }""")
            if not chip:
                self._log("标签页 %d 未找到工作模式模型按钮，跳过推理强度切换" % (slot.index + 1))
                return
            slot.page.mouse.click(chip["x"], chip["y"])

            def _find_effort_row():
                return slot.page.evaluate("""() => {
                  const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
                  const roots = Array.from(document.querySelectorAll(
                    '[data-radix-popper-content-wrapper],[role="menu"],[role="dialog"],[role="listbox"]'
                  )).filter(vis);
                  for (const root of roots) {
                    const hits = [];
                    for (const el of root.querySelectorAll('[role="menuitem"], button, div, span')) {
                      if (!vis(el) || el.children.length > 4) continue;
                      const t = (el.textContent || '').trim();
                      if (/推理强度/.test(t) && t.length < 30) {
                        const r = el.getBoundingClientRect();
                        hits.push({x: r.x + r.width / 2, y: r.y + r.height / 2});
                      }
                    }
                    if (hits.length) return hits[hits.length - 1];
                  }
                  return null;
                }""")

            row = self._wait_until(slot, _find_effort_row, timeout_s=2.2, interval_ms=120, cancel_ev=cancel_ev)
            if row:
                slot.page.mouse.move(row["x"], row["y"])

            def _find_effort_opt():
                return slot.page.evaluate("""(lv) => {
                  const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
                  const roots = Array.from(document.querySelectorAll(
                    '[data-radix-popper-content-wrapper],[role="menu"],[role="dialog"],[role="listbox"]'
                  )).filter(vis);
                  for (const root of roots) {
                    const hits = [];
                    for (const el of root.querySelectorAll('[role="menuitem"], [role="menuitemradio"], button, div, span')) {
                      if (!vis(el) || el.children.length > 2) continue;
                      if ((el.textContent || '').trim() === lv) {
                        const r = el.getBoundingClientRect();
                        hits.push({x: r.x + r.width / 2, y: r.y + r.height / 2});
                      }
                    }
                    if (hits.length) return hits[hits.length - 1];
                  }
                  return null;
                }""", label)

            opt = self._wait_until(slot, _find_effort_opt, timeout_s=1.5, interval_ms=100, cancel_ev=cancel_ev)
            if opt:
                slot.page.mouse.click(opt["x"], opt["y"])
                slot.page.wait_for_timeout(180)
            else:
                self._log("标签页 %d 推理强度菜单中未找到档位 %s（继续执行）" % (slot.index + 1, label))
            slot.page.keyboard.press("Escape")
            self._wait_until(
                slot,
                lambda: not slot.page.evaluate(
                    "() => !!document.querySelector('[data-radix-popper-content-wrapper],[role=\"menu\"]')"
                ),
                timeout_s=0.8,
                interval_ms=80,
                cancel_ev=cancel_ev,
            )
        except DoubaoError:
            raise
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
          } else if (!ratio && /^(?:比例\s*)?(自动比例|\d+:\d+)(\s*·\s*(保留背景|透明背景))?(\s+\d+K)?$/.test(t)) {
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

    def _click_menu_option(self, slot: WorkerPage, selector: str, label: str,
                           *, cancel_ev: threading.Event | None = None) -> bool:
        """Click an option strictly inside visible Radix popover/menu/dialog containers."""
        def _find_box():
            return slot.page.evaluate("""({selector, label}) => {
              const vis = el => { const r = el.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
              const roots = Array.from(document.querySelectorAll(
                '[data-radix-popper-content-wrapper],[role="menu"],[role="dialog"],[role="listbox"]'
              )).filter(vis);
              if (!roots.length) return null;
              const hits = [];
              for (const root of roots) {
                for (const el of root.querySelectorAll(selector)) {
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
              }
              return hits.length ? hits[hits.length - 1] : null;
            }""", {"selector": selector, "label": label})

        box = self._wait_until(slot, _find_box, timeout_s=1.8, interval_ms=100, cancel_ev=cancel_ev)
        if not box:
            return False
        slot.page.mouse.click(box["x"], box["y"])
        slot.page.wait_for_timeout(120)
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

    def _wait_image_labels(self, slot: WorkerPage, timeout_s: float = 3.5,
                           cancel_ev: threading.Event | None = None) -> dict:
        deadline = time.time() + timeout_s
        while True:
            if cancel_ev is not None and cancel_ev.is_set():
                raise DoubaoError("客户端已取消请求", code="cancelled", transport="ui")
            labels = self._image_labels(slot)
            if labels.get("model"):
                return labels
            if time.time() >= deadline:
                return labels
            slot.page.wait_for_timeout(120)

    def _try_open_image_skill(self, slot: WorkerPage, *, wait_s: float = 3.5,
                              cancel_ev: threading.Event | None = None) -> dict:
        """Click 图片生成 only after its toolbar coordinate settles (no layout-shift miss)."""
        page = slot.page
        labels = self._image_labels(slot)
        if labels.get("model"):
            return labels

        if len(self._slots) <= 1 or not self._headless:
            try:
                page.bring_to_front()
            except Exception:
                pass

        # Wait until readyState=complete and the skill button stops shifting
        # right as Doubao injects sibling pills (对话 / 项目) to its left.
        stable_deadline = time.time() + 4.5
        last_pos = None
        stable_hits = 0
        btn_info = None
        while time.time() < stable_deadline:
            if cancel_ev is not None and cancel_ev.is_set():
                raise DoubaoError("客户端已取消请求", code="cancelled", transport="ui")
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
            page.wait_for_timeout(150)

        if not btn_info:
            return self._image_labels(slot)

        # Re-read coordinates immediately before clicking to eliminate any last-ms shift.
        try:
            fresh = page.evaluate(self._IMAGE_SKILL_BTN_JS) or btn_info
            page.mouse.click(fresh["x"], fresh["y"])
        except Exception:
            pass

        labels = self._wait_image_labels(slot, timeout_s=wait_s, cancel_ev=cancel_ev)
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
            labels = self._wait_image_labels(slot, timeout_s=2.0, cancel_ev=cancel_ev)
        return labels

    def _ensure_image_skill(self, slot: WorkerPage, model: str, ratio: str,
                            cancel_ev: threading.Event | None = None) -> None:
        """Open 图片生成 and pin model + ratio through the real dropdowns."""
        page = slot.page
        labels = self._image_labels(slot)
        if not labels.get("model"):
            labels = self._try_open_image_skill(slot, wait_s=3.5, cancel_ev=cancel_ev)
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
            labels = self._try_open_image_skill(slot, wait_s=4.5, cancel_ev=cancel_ev)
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
            if not self._click_menu_option(slot, '[role="menuitem"]', model, cancel_ev=cancel_ev):
                page.keyboard.press("Escape")
                raise DoubaoError("「模型」下拉中找不到 %s，已拒绝发送" % model)
            labels = self._wait_until(
                slot,
                lambda: (
                    lbl if (lbl := self._image_labels(slot)).get("model")
                    and lbl["model"]["text"] == model else None
                ),
                timeout_s=2.0,
                interval_ms=100,
                cancel_ev=cancel_ev,
            ) or self._image_labels(slot)
            if not labels.get("model") or labels["model"]["text"] != model:
                raise DoubaoError("选择模型 %s 后界面仍显示 %r，已拒绝发送"
                                  % (model, (labels.get("model") or {}).get("text")))
            self._log("标签页 %d 已在「模型」下拉中选中 %s" % (slot.index + 1, model))

        want = ratio if ratio in UI_RATIO_LABELS else "auto"
        if ratio not in ("", "auto") and want == "auto":
            self._log("比例 %s 不在豆包可选列表中，改用自动比例" % ratio)
        cur = (labels.get("ratio") or {}).get("text") or ""
        if not labels.get("ratio"):
            try:
                row = page.evaluate("""() => { const t = document.querySelector('textarea, [contenteditable="true"]');
                  let n = t; for (let i = 0; i < 6 && n && n.parentElement; i++) n = n.parentElement;
                  return n ? (n.innerText || '').replace(/\\s+/g, ' ').slice(0, 160) : ''; }""")
            except Exception:
                row = ""
            raise DoubaoError("未找到「比例」按钮，已拒绝发送（输入区：%s）" % row)
        # Skip re-selecting ratio when current ratio already matches target (and not transparent bg).
        if not self._ratio_matches(cur, want):
            page.mouse.click(labels["ratio"]["x"], labels["ratio"]["y"])
            if not self._ratio_matches(cur, want) and not ("透明背景" in cur and self._ratio_matches(cur.replace("透明背景", "保留背景"), want)):
                if not self._click_menu_option(slot, "button", "自动" if want == "auto" else want, cancel_ev=cancel_ev):
                    page.keyboard.press("Escape")
                    raise DoubaoError("「比例」面板中找不到 %s，已拒绝发送" % want)
            latest_cur = (self._image_labels(slot).get("ratio") or {}).get("text") or cur
            if "透明背景" in latest_cur:
                self._click_menu_option(slot, '[role="menuitemradio"]', "保留背景", cancel_ev=cancel_ev)
            labels = self._wait_until(
                slot,
                lambda: (
                    lbl if self._ratio_matches(((lbl := self._image_labels(slot)).get("ratio") or {}).get("text", ""), want)
                    else None
                ),
                timeout_s=2.0,
                interval_ms=100,
                cancel_ev=cancel_ev,
            ) or self._image_labels(slot)
            if (labels.get("ratio") or {}).get("open") or page.evaluate(
                    "() => !!document.querySelector('[data-radix-popper-content-wrapper],[role=\"menu\"]')"):
                page.keyboard.press("Escape")
                self._wait_until(
                    slot,
                    lambda: not page.evaluate(
                        "() => !!document.querySelector('[data-radix-popper-content-wrapper],[role=\"menu\"]')"
                    ),
                    timeout_s=0.8,
                    interval_ms=80,
                    cancel_ev=cancel_ev,
                )
                labels = self._image_labels(slot)
            cur = (labels.get("ratio") or {}).get("text") or ""
            if not self._ratio_matches(cur, want):
                raise DoubaoError("选择比例 %s 后界面显示 %r，已拒绝发送" % (want, cur))
            self._log("标签页 %d 已选比例：%s" % (slot.index + 1, cur))
        if not labels.get("model") or labels["model"]["text"] != model:
            raise DoubaoError("设置比例后模型变为 %r，已拒绝发送"
                              % ((labels.get("model") or {}).get("text")))
        if (labels.get("model") or {}).get("open") or (labels.get("ratio") or {}).get("open"):
            page.keyboard.press("Escape")
            self._wait_until(
                slot,
                lambda: not page.evaluate(
                    "() => !!document.querySelector('[data-radix-popper-content-wrapper],[role=\"menu\"]')"
                ),
                timeout_s=0.6,
                interval_ms=80,
                cancel_ev=cancel_ev,
            )

    def _start_ui_turn(self, slot: WorkerPage, task: dict) -> None:
        """Prepare a clean thread in the tab and submit through the composer."""
        cancel_ev = task.get("_cancel")
        self._check_cancelled(task, transport="ui")
        page = slot.page
        if len(self._slots) <= 1 or not self._headless:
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
                self._start_new_thread(slot, work=work, cancel_ev=cancel_ev)
            self._check_cancelled(task, transport="ui")
            if work:
                self._pick_work_tab(slot, cancel_ev=cancel_ev)
            else:
                self._ensure_chat_tab(slot, cancel_ev=cancel_ev)

        self._check_cancelled(task, transport="ui")
        if work:
            effort = WORK_EFFORT_NAMES.get(
                task.get("reasoning_effort") or WORK_REASONING_EFFORT, "low")
            if slot.effort != effort:
                self._set_effort(slot, effort, cancel_ev=cancel_ev)
                slot.effort = effort
            if not self._work_tab_active(slot):
                raise DoubaoError("设置推理强度后“工作模式”丢失，已拒绝发送")

        self._check_cancelled(task, transport="ui")
        ui_ratio = task.get("ratio") or "auto"
        if image_skill:
            ui_ratio = ui_ratio if ui_ratio in UI_RATIO_LABELS else "auto"
            self._ensure_image_skill(slot, task["image_model"], ui_ratio, cancel_ev=cancel_ev)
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
                    self._wait_until(
                        slot,
                        lambda: not page.evaluate("() => !!document.querySelector('[data-testid=\"skill_input_exit_button\"]')"),
                        timeout_s=1.0,
                        interval_ms=100,
                        cancel_ev=cancel_ev,
                    )
            except DoubaoError:
                raise
            except Exception:
                pass

        self._check_cancelled(task, transport="ui")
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
        slot.failed_req_ids.clear()
        slot.finished_reqs.clear()
        slot.request_dispatched_at = 0.0
        slot.last_request_failed = ""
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

        self._check_cancelled(task, transport="ui")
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
        _READ_COMPOSER_JS = """() => {
          const el = document.querySelector('[data-testid="chat_input_input"] textarea') ||
                     document.querySelector('[data-testid="chat_input_input"] [contenteditable="true"]') ||
                     document.querySelector('textarea') ||
                     document.querySelector('[contenteditable="true"]');
          if (!el) return '';
          return (el.value !== undefined ? el.value : el.innerText || '').trim();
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
        entered = self._wait_until(
            slot,
            lambda: page.evaluate(_READ_COMPOSER_JS),
            timeout_s=1.0,
            interval_ms=80,
            cancel_ev=cancel_ev,
        )
        if not entered:
            page.keyboard.press("Escape")
            page.wait_for_timeout(180)
            self._check_cancelled(task, transport="ui")
            if box:
                try:
                    page.mouse.click(box["x"], box["y"])
                except Exception:
                    page.evaluate(_FOCUS_COMPOSER_JS)
            else:
                page.evaluate(_FOCUS_COMPOSER_JS)
            page.wait_for_timeout(120)
            page.keyboard.insert_text(prompt_text)
            entered2 = self._wait_until(
                slot,
                lambda: page.evaluate(_READ_COMPOSER_JS),
                timeout_s=1.0,
                interval_ms=80,
                cancel_ev=cancel_ev,
            )
            if not entered2:
                slot.reset_ui_thread()
                raise DoubaoError("无法向豆包输入框写入提示词，已放弃本次发送", transport="ui")
        page.wait_for_timeout(random.randint(120, 220))

        # Final pre-send cancellation & mode/model safety checks.
        self._check_cancelled(task, transport="ui")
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

        self._check_cancelled(task, transport="ui")
        page.keyboard.press("Enter")
        # Poll briefly for request dispatch (via on_request) rather than waiting
        # for HTTP response headers, preventing duplicate submission when TTFB > 450ms.
        self._wait_until(
            slot,
            lambda: bool(
                slot.request_dispatched_at
                or slot.responses
                or slot.fallback_responses
                or slot.ui_guard_violation
            ),
            timeout_s=0.6,
            interval_ms=80,
            cancel_ev=cancel_ev,
        )
        if (
            not slot.request_dispatched_at
            and not slot.responses
            and not slot.fallback_responses
            and not slot.ui_guard_violation
        ):
            self._check_cancelled(task, transport="ui")
            try:
                still_has_text = bool(page.evaluate(_READ_COMPOSER_JS))
            except Exception:
                still_has_text = False
            if still_has_text and not slot.request_dispatched_at:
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
                        if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
                        const r = el.getBoundingClientRect();
                        if (r.width > 0 && r.height > 0) {
                          return {x: r.x + r.width / 2, y: r.y + r.height / 2};
                        }
                      }
                      return null;
                    }""")
                    if send_box:
                        self._check_cancelled(task, transport="ui")
                        if not slot.request_dispatched_at:
                            page.mouse.click(send_box["x"], send_box["y"])
                            self._log("标签页 %d 回车未直接发送，已补点发送按钮" % (slot.index + 1))
                    else:
                        self._log("标签页 %d 回车后输入框仍有残留文本，且未定位到可用的发送按钮" % (slot.index + 1))
                except DoubaoError:
                    raise
                except Exception as exc:
                    self._log("标签页 %d 补点发送按钮异常: %s" % (slot.index + 1, exc))
        slot.turns += 1
        slot.turns_since_recycle += 1
        slot.thread_kind = target_kind
        slot.thread_key = conv_key
        slot.thread_turns = (slot.thread_turns + 1) if can_reuse else 1
        task["_started"] = time.time()
        task["_next_poll_at"] = 0.0

    def _cancel_ui_generation(self, slot: WorkerPage) -> None:
        """Stop active UI generation and isolate the tab so late images never pollute next turn."""
        page = slot.page
        try:
            if page.is_closed():
                slot.reset_ui_thread()
                return
        except Exception:
            slot.reset_ui_thread()
            return
        try:
            stopped = bool(page.evaluate("""() => {
              const vis = el => {
                if (!el || el.disabled) return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
              };
              const selectors = [
                '[data-testid="chat_input_local_break_button"]',
                'button[data-testid*="break"]',
                'button[data-testid*="stop"]',
                'button[aria-label*="停止"]',
                '[role="button"][aria-label*="停止"]',
              ];
              for (const sel of selectors) {
                const el = document.querySelector(sel);
                if (vis(el)) {
                  el.click();
                  return true;
                }
              }
              for (const el of document.querySelectorAll('button, [role="button"]')) {
                if (!vis(el)) continue;
                const t = (el.textContent || '').trim();
                if (t === '停止生成' || t === '停止回答' || t === '停止') {
                  el.click();
                  return true;
                }
              }
              return false;
            }"""))
            if stopped:
                self._log("标签页 %d 已点击页面「停止生成」中止已取消的请求" % (slot.index + 1))
                page.wait_for_timeout(250)
        except Exception:
            pass
        # Navigate away to isolate the tab from trailing SSE events / late images.
        try:
            page.goto("about:blank", wait_until="domcontentloaded", timeout=5000)
        except Exception:
            pass
        if not self._stop.is_set():
            try:
                page.goto(DOUBAO_HOME, wait_until="domcontentloaded", timeout=30000)
                self._wait_for_composer(slot, timeout_s=8.0)
            except Exception:
                pass
        slot.work_mode = False
        slot.effort = None
        slot.reset_ui_thread()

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
            self._cancel_ui_generation(slot)
            raise DoubaoError("客户端已取消请求", code="cancelled", transport="ui")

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
            dispatched = bool(slot.request_dispatched_at)
            req_failed = slot.last_request_failed
            slot.reset_ui_thread()
            diag: dict[str, Any] = {}
            try:
                diag = page.evaluate("""() => {
                  const url = location.href || '';
                  const bodyText = (document.body && document.body.innerText || '').slice(0, 800);
                  const hasComposer = !!document.querySelector(
                    '[data-testid="chat_input_input"], textarea, [contenteditable="true"]'
                  );
                  const loginPage = (/\\/(?:login|signin|passport)|passport\\.|accounts\\./i.test(url)) ||
                    (/登录|扫码登录|手机号登录|密码登录/.test(bodyText) && !hasComposer);
                  const hasCaptcha = !!document.querySelector(
                    '[class*="captcha" i], [id*="captcha" i], [class*="verify" i], [data-testid*="verify"], ' +
                    'iframe[src*="verify"], iframe[src*="captcha"], .secsdk-captcha-drag-wrapper'
                  ) || /安全验证|拖动滑块|人机验证|点击验证/.test(bodyText);
                  const comp = document.querySelector('[data-testid="chat_input_input"] textarea') ||
                               document.querySelector('[data-testid="chat_input_input"] [contenteditable="true"]') ||
                               document.querySelector('textarea') ||
                               document.querySelector('[contenteditable="true"]');
                  const compText = comp ? (comp.value !== undefined ? comp.value : comp.innerText || '') : '';
                  const sendBtn = document.querySelector('[data-testid="chat_input_send_button"]') ||
                                  document.querySelector('button[data-testid*="send"]') ||
                                  document.querySelector('button[aria-label*="发送"]') ||
                                  document.querySelector('button[type="submit"]');
                  const sendDisabled = sendBtn ? (!!sendBtn.disabled || sendBtn.getAttribute('aria-disabled') === 'true') : null;
                  return {
                    url,
                    login_page: loginPage,
                    has_captcha_dialog: hasCaptcha,
                    composer_len: compText.trim().length,
                    send_disabled: sendDisabled,
                  };
                }""") or {}
            except Exception:
                diag = {}
            diag["dispatched"] = dispatched
            diag["last_request_failed"] = req_failed
            self._log("标签页 %d 25s 未收到响应诊断: %s" % (slot.index + 1, diag))
            if diag.get("login_page"):
                self._notify_session_expired("UI 发送超时检测页面跳转登录页 (%s)" % (diag.get("url") or ""))
                raise DoubaoError(
                    "豆包登录态已失效（页面已跳转登录），请重新提取或导入 Cookie",
                    code="session_expired",
                    http_status=401,
                    transport="ui",
                )
            details = []
            if diag.get("has_captcha_dialog"):
                details.append("页面存在验证码/安全验证弹窗")
            if dispatched:
                details.append("请求已发出但未收到响应头")
            if req_failed:
                details.append("requestfailed=%s" % req_failed)
            if diag.get("composer_len"):
                details.append("输入框残留%d字" % int(diag["composer_len"]))
            if diag.get("send_disabled") is True:
                details.append("发送按钮为禁用状态")
            if diag.get("url"):
                details.append("url=%s" % str(diag["url"])[:96])
            hint = ("（%s）" % "；".join(details)) if details else ""
            label = "生图" if had_guard else ("工作模式" if task.get("work") else "对话")
            raise DoubaoError(
                "按下发送后 25 秒内页面未发出%s请求%s，已放弃本次任务" % (label, hint),
                risk_control=bool(diag.get("has_captcha_dialog")),
                transport="ui",
            )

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
        try:
            resp_status = int(resp.status)
        except Exception:
            resp_status = 0
        if resp_status in (401, 403):
            self._notify_session_expired("UI /chat/completion 返回 HTTP %d" % resp_status)
            slot.reset_ui_thread()
            raise DoubaoError(
                "豆包登录态已失效 (HTTP %d)，请重新提取或导入 Cookie" % resp_status,
                code="session_expired",
                http_status=401,
                transport="ui",
            )
        if resp_status == 429:
            slot.reset_ui_thread()
            raise DoubaoError(
                "豆包上游返回 HTTP 429 限流",
                code=429,
                risk_control=True,
                http_status=429,
                transport="ui",
            )

        resp_req_id = id(resp.request)
        resp_finished = resp_req_id in slot.finished_req_ids
        resp_failed = resp_req_id in slot.failed_req_ids

        # Fast & authoritative path: ONLY call resp.text() after requestfinished
        # has fired so the single-threaded _loop() can never block on an open SSE stream.
        if resp_finished:
            if task.get("_sse_text") is None:
                if resp_failed:
                    task["_sse_text"] = ""
                else:
                    try:
                        task["_sse_text"] = resp.text()
                    except Exception as exc:
                        self._log("读取响应流失败: %s" % exc)
                        task["_sse_text"] = ""
                task["_resp_done_at"] = now
            text = task["_sse_text"]
            rendered = []
            if resp_failed and not text.strip():
                rendered = self._late_images(slot, task)
                if not rendered:
                    slot.reset_ui_thread()
                    raise DoubaoError(
                        "页面响应流异常中断: %s" % (slot.last_request_failed or "requestfailed"),
                        transport="ui",
                    )
            sse_events = parse_sse(text)
            sse_error = find_error(sse_events)
            sse_images = extract_images(sse_events)
            if is_img_turn and not sse_images and not sse_error and not rendered:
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

        # Stream still open (resp_finished=False): NEVER call resp.text()!
        # Inspect stop-generation button visibility + last assistant message
        # container via textContent (no full-page document.body.innerText reflow).
        state = page.evaluate("""(base) => {
          const vis = el => {
            if (!el) return false;
            const r = el.getBoundingClientRect();
            return r.width > 0 && r.height > 0;
          };
          const imgKey = u => {
            const s = String(u || '');
            const m = s.match(/rc_gen_image\\/([^~/?#.]+)/);
            return m ? ('rc_gen_image/' + m[1]) : s.split('?')[0].split('~')[0];
          };
          const seen = new Set(base);
          const fresh = Array.from(document.querySelectorAll('img')).filter(i => {
            const src = i.currentSrc || i.src || '';
            if (!/rc_gen_image/.test(src)) return false;
            if ((i.naturalWidth || 0) < 400 || (i.naturalHeight || 0) < 400) return false;
            const k = imgKey(src);
            return !!k && !seen.has(k);
          });

          // 1. Check stop-generation button visibility.
          let hasStopBtn = false;
          const stopSelectors = [
            '[data-testid="chat_input_local_break_button"]',
            'button[data-testid*="break"]',
            'button[data-testid*="stop"]',
            'button[aria-label*="停止"]',
            '[role="button"][aria-label*="停止"]',
          ];
          for (const sel of stopSelectors) {
            const el = document.querySelector(sel);
            if (vis(el) && !el.disabled) { hasStopBtn = true; break; }
          }
          if (!hasStopBtn) {
            for (const el of document.querySelectorAll('button, [role="button"]')) {
              if (!vis(el) || el.disabled) continue;
              const t = (el.textContent || '').trim();
              if (t === '停止生成' || t === '停止回答' || t === '停止') {
                hasStopBtn = true;
                break;
              }
            }
          }

          // 2. Inspect ONLY the last assistant message container (no full-page innerText).
          const inExcluded = el => !!el.closest(
            'aside, nav, [data-testid*="sidebar"], [data-testid*="sider"], ' +
            '[data-testid="chat_input"], [data-testid="chat_input_input"]'
          );
          const msgNodes = Array.from(document.querySelectorAll(
            '[data-testid="receive_message"], [data-testid="message_content"], ' +
            '[data-message-role="assistant"], [data-testid*="assistant"]'
          )).filter(el => !inExcluded(el));
          const lastMsg = msgNodes.length ? msgNodes[msgNodes.length - 1] : null;
          const rawText = lastMsg ? (lastMsg.textContent || '') : '';
          const tail = rawText.slice(-300);
          const hasSpinner = !!(lastMsg && lastMsg.querySelector(
            '[aria-busy="true"], .animate-spin, [class*="loading"], [class*="thinking"], [class*="typing"]'
          ));
          const busyText = /正在生成图片|正在思考|生成中|处理中|正在调度资源|思考中|分析中/.test(tail);
          return {
            fresh: fresh.length,
            tail,
            msgLen: rawText.length,
            hasStopBtn,
            busy: hasStopBtn || hasSpinner || busyText,
          };
        }""", task["_baseline"])

        # Never interrupt an active generation while SSE is still streaming and
        # the stop button or last assistant message indicates active work.
        if state["busy"]:
            task["_quiet"] = 0
            task["_wait_eof_since"] = 0.0
            task["_last_tail"] = state["tail"]
            task["_next_poll_at"] = now + 1.2
            return False

        if state["fresh"] >= 1:
            if not task.get("_fresh_since"):
                task["_fresh_since"] = now
            task["_quiet"] += 1
            min_fresh_elapsed = 15.0 if is_img_turn else 3.0
            if task["_quiet"] < 3 or (now - task["_started"]) < min_fresh_elapsed:
                task["_next_poll_at"] = now + 1.2
                return False
            if not task.get("_wait_eof_since"):
                task["_wait_eof_since"] = now
            wait_eof = now - task["_wait_eof_since"]
            eof_grace = 15.0 if is_img_turn else 4.5
            if wait_eof < eof_grace:
                task["_next_poll_at"] = now + 0.8
                return False
            rendered = self._late_images(slot, task)
            if rendered:
                self._log("标签页 %d 图片已渲染完成且响应流未关闭，直接使用页面结果避免阻塞其它标签页" % (slot.index + 1))
                res = self._build_ui_result(task, "", rendered)
                self._remember_slot_images(slot, res.get("images") or [])
                self._remember_slot_images(slot, rendered)
                slot.reset_ui_thread()
                task["result"] = res
                return True

        # No fresh images yet and resp_finished=False: keep waiting non-blockingly
        # for requestfinished (or timeout + grace); NEVER synchronously call resp.text().
        task["_last_tail"] = state["tail"]
        task["_next_poll_at"] = now + 1.2
        return False

    def _build_ui_result(self, task: dict, text: str, rendered: list) -> dict:
        events = parse_sse(text)
        error = find_error(events)
        if error:
            err_text = _format_upstream_error(error)
            if _is_auth_error(error):
                self._notify_session_expired(err_text)
                raise DoubaoError(
                    "豆包登录态已失效: %s" % err_text,
                    code="session_expired",
                    http_status=401,
                    transport="ui",
                    decision=error.get("decision"),
                )
            raise DoubaoError(err_text,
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
