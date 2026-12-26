"""Setup wizard: form parsing rules and the two admin-facing HTML pages.

Pure presentation/logic — no router here; routes live in apps.base.pages.
"""
import html
from urllib.parse import parse_qs

from typing import Any

from fastapi import Request
from fastapi.responses import HTMLResponse

from core.settings import DEFAULT_CONFIG, settings
from core.version import APP_VERSION


FILE_SIZE_UNITS = {"KB": 1024, "MB": 1024**2, "GB": 1024**3}
SAVE_TIME_UNITS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}
EXPIRE_STYLE_OPTIONS = [
    ("day", "按天"),
    ("hour", "按小时"),
    ("minute", "按分钟"),
    ("forever", "永久"),
    ("count", "按取件次数"),
]


def normalize_public_flag(value) -> int:
    if isinstance(value, str):
        return int(value.strip().lower() in {"1", "true", "on", "yes"})
    return int(bool(value))


def build_public_config() -> dict:
    return {
        "name": settings.name,
        "description": settings.description,
        "explain": settings.page_explain,
        "footer_content": settings.footer_content,
        "upload_size": settings.upload_size,
        "allowed_file_types": settings.allowed_file_types,
        "expire_style": settings.expire_style,
        "enable_chunk": settings.enable_chunk,
        "open_upload": settings.open_upload,
        "p2p_enabled": normalize_public_flag(getattr(settings, "p2p_enabled", 1)),
        "notify_title": settings.notify_title,
        "notify_content": settings.notify_content,
        "show_admin_address": normalize_public_flag(settings.show_admin_addr),
        "max_save_seconds": settings.max_save_seconds,
        "background": str(settings.background or ""),
    }


def build_public_meta() -> dict:
    return {
        "version": APP_VERSION,
        "api": {
            "legacy_config": "/",
            "public_config": "/api/v1/config",
            "health": "/health",
        },
        "features": {
            "chunk_upload": bool(settings.enable_chunk),
            "guest_upload": bool(settings.open_upload),
            "admin_address_visible": bool(normalize_public_flag(settings.show_admin_addr)),
            "expiration_modes": settings.expire_style,
        },
        "limits": {
            "upload_size": settings.upload_size,
            "allowed_file_types": settings.allowed_file_types,
            "max_save_seconds": settings.max_save_seconds,
            "upload_window_minutes": settings.upload_minute,
            "upload_window_count": settings.upload_count,
        },
    }





def get_form_value(data: dict[str, Any], key: str, default: str = "") -> str:
    value = data.get(key, default)
    if isinstance(value, list):
        value = value[-1] if value else default
    return str(value if value is not None else default)


def get_form_list(data: dict[str, Any], key: str) -> list[str]:
    value = data.get(key, [])
    if isinstance(value, list):
        return [str(item) for item in value if str(item)]
    if value:
        return [str(value)]
    return []


def normalize_bool_field(data: dict, key: str, default: bool) -> bool:
    if key not in data:
        return default
    return get_form_value(data, key).lower() in {"1", "true", "on", "yes"}


def parse_int_field(
    data: dict[str, Any],
    key: str,
    default: int,
    label: str,
    min_value: int = 0,
    max_value: int | None = None,
) -> int:
    raw_value = get_form_value(data, key, str(default)).strip()
    try:
        value = int(raw_value)
    except ValueError:
        raise ValueError(f"{label} 必须是整数")
    if value < min_value:
        raise ValueError(f"{label} 不能小于 {min_value}")
    if max_value is not None and value > max_value:
        raise ValueError(f"{label} 不能大于 {max_value}")
    return value


def parse_allowed_file_types(value: str) -> list[str]:
    items = [item.strip() for item in value.split(",") if item.strip()]
    return items or ["*"]


def parse_setup_options(data: dict) -> dict:
    upload_size_unit = get_form_value(data, "upload_size_unit", "MB").upper()
    if upload_size_unit not in FILE_SIZE_UNITS:
        raise ValueError("文件大小单位不正确")
    upload_size_value = parse_int_field(
        data, "upload_size_value", 10, "文件大小限制", min_value=1
    )

    save_time_unit = get_form_value(data, "save_time_unit", "day")
    if save_time_unit not in SAVE_TIME_UNITS:
        raise ValueError("最长保存时间单位不正确")
    save_time_value = parse_int_field(
        data, "save_time_value", 0, "最长保存时间", min_value=0
    )

    expire_styles = get_form_list(data, "expire_style")
    valid_expire_styles = {style for style, _label in EXPIRE_STYLE_OPTIONS}
    expire_styles = [style for style in expire_styles if style in valid_expire_styles]
    if not expire_styles:
        raise ValueError("至少需要选择一种过期方式")

    code_generate_type = get_form_value(
        data, "code_generate_type", DEFAULT_CONFIG["code_generate_type"]
    )
    if code_generate_type not in {"number", "secret"}:
        raise ValueError("提取码类型不正确")

    return {
        "allowed_file_types": parse_allowed_file_types(
            get_form_value(data, "allowed_file_types", "*")
        ),
        "code_generate_type": code_generate_type,
        "enable_chunk": int(normalize_bool_field(data, "enable_chunk", False)),
        "error_count": parse_int_field(
            data, "error_count", DEFAULT_CONFIG["error_count"], "取件错误次数限制", 1
        ),
        "error_minute": parse_int_field(
            data, "error_minute", DEFAULT_CONFIG["error_minute"], "取件错误检测窗口", 1
        ),
        "login_count": parse_int_field(
            data, "login_count", DEFAULT_CONFIG["login_count"], "登录失败次数限制", 1
        ),
        "login_minute": parse_int_field(
            data, "login_minute", DEFAULT_CONFIG["login_minute"], "登录失败检测窗口", 1
        ),
        "expire_style": expire_styles,
        "max_save_seconds": save_time_value * SAVE_TIME_UNITS[save_time_unit],
        "open_upload": int(normalize_bool_field(data, "open_upload", True)),
        "upload_count": parse_int_field(
            data, "upload_count", DEFAULT_CONFIG["upload_count"], "上传次数限制", 1
        ),
        "upload_minute": parse_int_field(
            data, "upload_minute", DEFAULT_CONFIG["upload_minute"], "上传检测窗口", 1
        ),
        "upload_size": upload_size_value * FILE_SIZE_UNITS[upload_size_unit],
    }

def build_expire_style_inputs(selected_styles: list[str]) -> str:
    inputs = []
    selected = set(selected_styles)
    for style, label in EXPIRE_STYLE_OPTIONS:
        checked = " checked" if style in selected else ""
        inputs.append(
            f'<label class="chip-check"><input type="checkbox" name="expire_style" value="{html.escape(style, quote=True)}"{checked}><span>{html.escape(label, quote=True)}</span></label>'
        )
    return "\n            ".join(inputs)


def _logo_mark_svg(size: int = 32) -> str:
    return (
        f'<svg width="{size}" height="{size}" viewBox="0 0 32 32" aria-hidden="true" class="logo-svg">'
        '<rect width="32" height="32" rx="8" fill="var(--ink)"/>'
        '<rect x="6" y="6" width="9" height="9" rx="2" fill="var(--paper)"/>'
        '<rect x="17" y="6" width="9" height="9" rx="2" fill="var(--paper)"/>'
        '<rect x="6" y="17" width="9" height="9" rx="2" fill="var(--paper)"/>'
        '<rect x="17" y="17" width="9" height="9" rx="2" fill="var(--signal)"/>'
        "</svg>"
    )


def _shared_theme_styles() -> str:
    return """
    :root {
      --paper: #f2f1ec;
      --panel: #fbfbf8;
      --sunk: #e8e7e1;
      --ink: #121211;
      --ink-2: #57564f;
      --ink-3: #8f8e86;
      --line: rgb(18 18 17 / 0.1);
      --line-2: rgb(18 18 17 / 0.2);
      --signal: #ff5a1f;
      --on-signal: #121211;
      --ok: #10a36c;
      --warn: #e19b00;
      --bad: #e5484d;
      --shadow: 0 1px 0 rgb(18 18 17 / 0.04), 0 22px 54px -26px rgb(18 18 17 / 0.22);
      --chevron: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='16' height='16' fill='none' stroke='%2357564f' stroke-width='2' stroke-linecap='round' stroke-linejoin='round' viewBox='0 0 24 24'%3E%3Cpath d='m6 9 6 6 6-6'/%3E%3C/svg%3E");
      color-scheme: light;
    }
    @media (prefers-color-scheme: dark) {
      :root:not([data-theme='light']) {
        --paper: #0d0d0c;
        --panel: #151514;
        --sunk: #1d1d1b;
        --ink: #efeee9;
        --ink-2: #a5a49d;
        --ink-3: #87867f;
        --line: rgb(239 238 233 / 0.08);
        --line-2: rgb(239 238 233 / 0.16);
        --signal: #ff6a33;
        --on-signal: #121211;
        --ok: #2fc48a;
        --warn: #f3b31d;
        --bad: #ff5f63;
        --shadow: 0 1px 0 rgb(0 0 0 / 0.4), 0 24px 60px -24px rgb(0 0 0 / 0.72);
        --chevron: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='16' height='16' fill='none' stroke='%23a5a49d' stroke-width='2' stroke-linecap='round' stroke-linejoin='round' viewBox='0 0 24 24'%3E%3Cpath d='m6 9 6 6 6-6'/%3E%3C/svg%3E");
        color-scheme: dark;
      }
    }
    :root[data-theme='dark'] {
      --paper: #0d0d0c;
      --panel: #151514;
      --sunk: #1d1d1b;
      --ink: #efeee9;
      --ink-2: #a5a49d;
      --ink-3: #87867f;
      --line: rgb(239 238 233 / 0.08);
      --line-2: rgb(239 238 233 / 0.16);
      --signal: #ff6a33;
      --on-signal: #121211;
      --ok: #2fc48a;
      --warn: #f3b31d;
      --bad: #ff5f63;
      --shadow: 0 1px 0 rgb(0 0 0 / 0.4), 0 24px 60px -24px rgb(0 0 0 / 0.72);
      --chevron: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='16' height='16' fill='none' stroke='%23a5a49d' stroke-width='2' stroke-linecap='round' stroke-linejoin='round' viewBox='0 0 24 24'%3E%3Cpath d='m6 9 6 6 6-6'/%3E%3C/svg%3E");
      color-scheme: dark;
    }
    * { box-sizing: border-box; }
    html { -webkit-text-size-adjust: 100%; }
    body {
      margin: 0;
      min-height: 100svh;
      display: grid;
      place-items: center;
      padding: 20px 14px;
      font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", "Segoe UI", system-ui, sans-serif;
      background:
        radial-gradient(640px 320px at 82% -6%, color-mix(in oklab, var(--signal) 10%, transparent), transparent 70%),
        var(--paper);
      color: var(--ink);
      -webkit-font-smoothing: antialiased;
    }
    .mono {
      font-family: ui-monospace, "SF Mono", "JetBrains Mono", Menlo, Consolas, monospace;
      font-variant-numeric: tabular-nums;
    }
    .logo-svg { flex: 0 0 auto; display: block; }
    .theme-btn {
      width: 36px;
      height: 36px;
      display: grid;
      place-items: center;
      padding: 0;
      border: 1px solid var(--line);
      border-radius: 999px;
      background: transparent;
      color: var(--ink-2);
      cursor: pointer;
      transition: color .18s ease, background-color .18s ease, border-color .18s ease;
    }
    .theme-btn:hover {
      color: var(--ink);
      background: var(--sunk);
      border-color: var(--line-2);
    }
    .theme-btn:focus-visible {
      outline: 2px solid var(--signal);
      outline-offset: 2px;
    }
    .icon-sun { display: none; }
    .icon-moon { display: block; }
    :root[data-theme='dark'] .icon-sun { display: block; }
    :root[data-theme='dark'] .icon-moon { display: none; }
    @media (prefers-color-scheme: dark) {
      :root:not([data-theme='light']) .icon-sun { display: block; }
      :root:not([data-theme='light']) .icon-moon { display: none; }
    }"""


def _theme_init_script() -> str:
    return (
        "<script>(function(){try{var t=localStorage.getItem('fcb_setup_theme');"
        "if(t==='dark'||t==='light'){document.documentElement.setAttribute('data-theme',t);}}"
        "catch(e){}})();</script>"
    )


def _theme_toggle_button_html() -> str:
    return (
        '<button type="button" class="theme-btn" id="theme-toggle" aria-label="切换深浅色主题" title="切换深浅色主题">'
        '<svg class="icon-moon" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M12 3a6 6 0 0 0 9 9 9 9 0 1 1-9-9Z"/></svg>'
        '<svg class="icon-sun" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<circle cx="12" cy="12" r="4"/><path d="M12 2v2m0 16v2M4.93 4.93l1.41 1.41m11.32 11.32 1.41 1.41M2 12h2m16 0h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>'
        "</button>"
    )


def _eye_icon_svg(hidden: bool = False) -> str:
    if hidden:
        return (
            '<svg class="eye-off" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
            '<path d="M10.733 5.076a10.744 10.744 0 0 1 11.205 6.575 1 1 0 0 1 0 .696 10.747 10.747 0 0 1-1.444 2.49"/>'
            '<path d="M14.084 14.158a3 3 0 0 1-4.242-4.242"/>'
            '<path d="M17.479 17.499a10.75 10.75 0 0 1-15.417-5.151 1 1 0 0 1 0-.696 10.75 10.75 0 0 1 4.446-5.143"/>'
            '<path d="m2 2 20 20"/></svg>'
        )
    return (
        '<svg class="eye-on" width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M2.062 12.348a1 1 0 0 1 0-.696 10.75 10.75 0 0 1 19.876 0 1 1 0 0 1 0 .696 10.75 10.75 0 0 1-19.876 0"/>'
        '<circle cx="12" cy="12" r="3"/></svg>'
    )


def build_setup_page(error: str = "", form: dict | None = None) -> str:
    form = form or {}
    escaped_error = html.escape(error, quote=True)
    escaped_version = html.escape(APP_VERSION, quote=True)
    escaped_site_name = html.escape(
        get_form_value(form, "site_name", DEFAULT_CONFIG["name"]), quote=True
    )
    escaped_allowed_types = html.escape(
        get_form_value(form, "allowed_file_types", "*"), quote=True
    )
    upload_size_value = html.escape(
        get_form_value(form, "upload_size_value", "10"), quote=True
    )
    upload_size_unit = get_form_value(form, "upload_size_unit", "MB").upper()
    save_time_value = html.escape(
        get_form_value(form, "save_time_value", "0"), quote=True
    )
    save_time_unit = get_form_value(form, "save_time_unit", "day")
    upload_minute = html.escape(
        get_form_value(form, "upload_minute", str(DEFAULT_CONFIG["upload_minute"])),
        quote=True,
    )
    upload_count = html.escape(
        get_form_value(form, "upload_count", str(DEFAULT_CONFIG["upload_count"])),
        quote=True,
    )
    error_minute = html.escape(
        get_form_value(form, "error_minute", str(DEFAULT_CONFIG["error_minute"])),
        quote=True,
    )
    error_count = html.escape(
        get_form_value(form, "error_count", str(DEFAULT_CONFIG["error_count"])),
        quote=True,
    )
    login_minute = html.escape(
        get_form_value(form, "login_minute", str(DEFAULT_CONFIG["login_minute"])),
        quote=True,
    )
    login_count = html.escape(
        get_form_value(form, "login_count", str(DEFAULT_CONFIG["login_count"])),
        quote=True,
    )
    open_upload_enabled = normalize_bool_field(form, "open_upload", True)
    open_upload_checked = " checked" if open_upload_enabled else ""
    chunk_checked = (
        " checked" if normalize_bool_field(form, "enable_chunk", False) else ""
    )
    code_generate_type = get_form_value(
        form, "code_generate_type", DEFAULT_CONFIG["code_generate_type"]
    )
    selected_expire_styles = get_form_list(form, "expire_style") or list(
        DEFAULT_CONFIG["expire_style"]
    )
    expire_style_inputs = build_expire_style_inputs(selected_expire_styles)
    size_unit_options = "\n              ".join(
        f'<option value="{unit}"{" selected" if unit == upload_size_unit else ""}>{unit}</option>'
        for unit in FILE_SIZE_UNITS
    )
    save_time_unit_options = "\n              ".join(
        f'<option value="{unit}"{" selected" if unit == save_time_unit else ""}>{label}</option>'
        for unit, label in [
            ("second", "秒"),
            ("minute", "分钟"),
            ("hour", "小时"),
            ("day", "天"),
        ]
    )
    code_type_options = "\n              ".join(
        f'<option value="{value}"{" selected" if value == code_generate_type else ""}>{label}</option>'
        for value, label in [("number", "数字"), ("secret", "随机字符")]
    )

    adv_open_attr = " open" if (error and "密码" not in error) else ""
    guest_summary = "允许游客" if open_upload_enabled else "仅管理员"
    code_summary = "随机字符" if code_generate_type == "secret" else "纯数字"
    summary_text = html.escape(
        f"{get_form_value(form, 'upload_size_value', '10')} {upload_size_unit}"
        f" · {guest_summary} · {len(selected_expire_styles)} 种过期 · {code_summary}",
        quote=True,
    )
    error_block = (
        f'<div class="alert" id="server-alert" role="alert">{escaped_error}</div>'
        if escaped_error
        else ""
    )

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>初始化 FileCodeBox</title>
  {_theme_init_script()}
  <style>
    {_shared_theme_styles()}
    .card {{
      width: min(100%, 600px);
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 30px;
      padding: 26px 26px 22px;
      box-shadow: var(--shadow);
      animation: rise .45s cubic-bezier(0.2, 0.9, 0.1, 1) both;
    }}
    @keyframes rise {{
      from {{ opacity: 0; transform: translateY(10px); }}
      to {{ opacity: 1; transform: translateY(0); }}
    }}
    .topbar {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      margin-bottom: 24px;
    }}
    .brand {{
      display: flex;
      align-items: center;
      gap: 10px;
      min-width: 0;
    }}
    .brand-name {{
      font-size: 15px;
      font-weight: 700;
      letter-spacing: -0.01em;
    }}
    .ver-pill {{
      display: inline-flex;
      align-items: center;
      height: 22px;
      padding: 0 8px;
      border-radius: 999px;
      background: var(--sunk);
      color: var(--ink-2);
      font-size: 11px;
      font-weight: 600;
    }}
    .hero {{
      margin-bottom: 22px;
    }}
    .serial {{
      font-size: 11px;
      font-weight: 600;
      letter-spacing: 0.18em;
      color: var(--ink-3);
      text-transform: uppercase;
      margin-bottom: 8px;
    }}
    h1 {{
      margin: 0;
      font-size: clamp(26px, 4vw, 32px);
      line-height: 1.15;
      letter-spacing: -0.03em;
      font-weight: 700;
    }}
    form {{
      margin: 0;
      display: flex;
      flex-direction: column;
      gap: 16px;
    }}
    .alert {{
      padding: 11px 14px;
      border-radius: 14px;
      background: color-mix(in oklab, var(--bad) 12%, transparent);
      border: 1px solid color-mix(in oklab, var(--bad) 26%, transparent);
      color: var(--bad);
      font-size: 13px;
      font-weight: 500;
      line-height: 1.45;
    }}
    .alert[hidden] {{ display: none; }}
    .field {{
      display: flex;
      flex-direction: column;
      gap: 7px;
      min-width: 0;
    }}
    .label-row {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }}
    label.lbl {{
      font-size: 13px;
      font-weight: 600;
      color: var(--ink-2);
    }}
    .gen-btn {{
      display: inline-flex;
      align-items: center;
      gap: 4px;
      border: 0;
      background: transparent;
      padding: 2px 6px;
      border-radius: 999px;
      color: var(--ink-2);
      font: inherit;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
      transition: color .15s ease, background-color .15s ease;
    }}
    .gen-btn:hover {{
      color: var(--ink);
      background: var(--sunk);
    }}
    .gen-btn:focus-visible {{
      outline: 2px solid var(--signal);
      outline-offset: 1px;
    }}
    input[type="text"],
    input[type="password"],
    input[type="number"],
    input:not([type]),
    select {{
      width: 100%;
      height: 44px;
      border: 1px solid var(--line);
      border-radius: 14px;
      padding: 0 14px;
      font: inherit;
      font-size: 15px;
      color: var(--ink);
      background: var(--paper);
      outline: none;
      transition: border-color .18s ease, box-shadow .18s ease, background-color .18s ease;
    }}
    input:focus, select:focus {{
      border-color: var(--line-2);
      background: var(--panel);
      box-shadow: 0 0 0 3px color-mix(in oklab, var(--signal) 18%, transparent);
    }}
    select {{
      appearance: none;
      -webkit-appearance: none;
      padding: 0 34px 0 12px;
      line-height: 1.25;
      background-image: var(--chevron);
      background-repeat: no-repeat;
      background-position: right 11px center;
      background-size: 15px 15px;
      cursor: pointer;
    }}
    .pw-wrap {{
      position: relative;
    }}
    .pw-wrap input {{
      padding-right: 46px;
      letter-spacing: 0.02em;
    }}
    .eye-btn {{
      position: absolute;
      right: 4px;
      top: 50%;
      transform: translateY(-50%);
      width: 36px;
      height: 36px;
      display: grid;
      place-items: center;
      padding: 0;
      border: 0;
      border-radius: 10px;
      background: transparent;
      color: var(--ink-3);
      cursor: pointer;
      transition: color .15s ease, background-color .15s ease;
    }}
    .eye-btn:hover {{
      color: var(--ink);
      background: color-mix(in oklab, var(--ink) 6%, transparent);
    }}
    .eye-btn:focus-visible {{
      outline: 2px solid var(--signal);
      outline-offset: 0;
    }}
    .eye-btn .eye-off {{ display: none; }}
    .eye-btn[aria-pressed='true'] .eye-on {{ display: none; }}
    .eye-btn[aria-pressed='true'] .eye-off {{ display: block; }}
    .strength-row {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      margin-top: 1px;
    }}
    .strength-row[hidden] {{ display: none; }}
    .bars {{
      display: grid;
      grid-template-columns: repeat(4, 1fr);
      gap: 5px;
      width: 112px;
      flex: 0 0 auto;
    }}
    .bar {{
      height: 4px;
      border-radius: 999px;
      background: var(--sunk);
      transition: background-color .2s ease;
    }}
    .bars[data-level='1'] .bar:nth-child(-n+1) {{ background: var(--bad); }}
    .bars[data-level='2'] .bar:nth-child(-n+2) {{ background: var(--warn); }}
    .bars[data-level='3'] .bar:nth-child(-n+3) {{ background: var(--ok); }}
    .bars[data-level='4'] .bar {{ background: var(--ok); }}
    .hint {{
      font-size: 12px;
      color: var(--ink-3);
      line-height: 1.4;
    }}
    .hint:empty {{ display: none; }}
    .hint.ok {{ color: var(--ok); }}
    .hint.warn {{ color: var(--warn); }}
    .hint.bad {{ color: var(--bad); }}
    /* Collapsible advanced section */
    details.adv {{
      border: 1px solid var(--line);
      border-radius: 20px;
      background: color-mix(in oklab, var(--sunk) 50%, var(--panel));
      overflow: hidden;
    }}
    details.adv > summary {{
      list-style: none;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
      padding: 13px 16px;
      cursor: pointer;
      user-select: none;
      transition: background-color .15s ease;
    }}
    details.adv > summary::-webkit-details-marker {{ display: none; }}
    details.adv > summary:hover {{
      background: color-mix(in oklab, var(--sunk) 72%, transparent);
    }}
    details.adv > summary:focus-visible {{
      outline: 2px solid var(--signal);
      outline-offset: -2px;
    }}
    .adv-meta {{
      min-width: 0;
      display: flex;
      flex-direction: column;
      gap: 3px;
    }}
    .adv-title {{
      font-size: 13.5px;
      font-weight: 650;
      color: var(--ink);
    }}
    .adv-summary {{
      font-size: 11.5px;
      color: var(--ink-3);
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }}
    .adv-chev {{
      flex: 0 0 auto;
      color: var(--ink-3);
      transition: transform .22s cubic-bezier(0.2, 0.9, 0.1, 1);
    }}
    details.adv[open] .adv-chev {{
      transform: rotate(180deg);
    }}
    .adv-body {{
      padding: 2px 16px 16px;
      display: flex;
      flex-direction: column;
      gap: 16px;
      border-top: 1px solid var(--line);
    }}
    .group {{
      padding-top: 14px;
      display: flex;
      flex-direction: column;
      gap: 12px;
    }}
    .group + .group {{
      border-top: 1px dashed var(--line);
    }}
    .group-title {{
      font-size: 11.5px;
      font-weight: 700;
      letter-spacing: 0.06em;
      color: var(--ink-3);
    }}
    .two-col {{
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 12px;
    }}
    .size-row {{
      display: grid;
      grid-template-columns: minmax(0, 1fr) 92px;
      gap: 8px;
    }}
    .rate-row {{
      display: grid;
      grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr);
      gap: 8px;
      align-items: center;
    }}
    .rate-sep {{
      color: var(--ink-3);
      font-size: 13px;
      font-weight: 600;
    }}
    .affix {{
      position: relative;
      display: flex;
      align-items: center;
    }}
    .affix input {{
      padding-right: 40px;
    }}
    .affix span {{
      position: absolute;
      right: 12px;
      font-size: 12px;
      color: var(--ink-3);
      pointer-events: none;
    }}
    .adv input[type="number"],
    .adv input[type="text"],
    .adv input:not([type]),
    .adv select {{
      height: 40px;
      border-radius: 12px;
      font-size: 14px;
      background-color: var(--panel);
    }}
    /* Pure CSS toggle switch */
    .switch-grid {{
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 10px;
    }}
    .switch-row {{
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      min-height: 44px;
      padding: 8px 12px;
      border: 1px solid var(--line);
      border-radius: 14px;
      background: var(--panel);
      cursor: pointer;
      transition: border-color .15s ease;
    }}
    .switch-row:hover {{ border-color: var(--line-2); }}
    .switch-label {{
      font-size: 13px;
      font-weight: 550;
      color: var(--ink);
    }}
    .switch {{
      position: relative;
      flex: 0 0 auto;
      width: 38px;
      height: 22px;
    }}
    .switch input {{
      position: absolute;
      opacity: 0;
      width: 1px;
      height: 1px;
      margin: 0;
    }}
    .switch-track {{
      position: absolute;
      inset: 0;
      border-radius: 999px;
      background: var(--sunk);
      border: 1px solid var(--line);
      transition: background-color .2s ease, border-color .2s ease;
    }}
    .switch-track::after {{
      content: "";
      position: absolute;
      left: 2px;
      top: 50%;
      width: 16px;
      height: 16px;
      border-radius: 50%;
      background: var(--panel);
      box-shadow: 0 1px 3px rgb(0 0 0 / 0.22);
      transform: translateY(-50%);
      transition: transform .2s cubic-bezier(0.2, 0.9, 0.1, 1);
    }}
    .switch input:checked + .switch-track {{
      background: var(--ink);
      border-color: var(--ink);
    }}
    .switch input:checked + .switch-track::after {{
      transform: translate(16px, -50%);
      background: var(--paper);
    }}
    .switch input:focus-visible + .switch-track {{
      outline: 2px solid var(--signal);
      outline-offset: 2px;
    }}
    /* Pill-chip checkboxes */
    .chips {{
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
    }}
    .chip-check {{
      position: relative;
      display: inline-flex;
      cursor: pointer;
      user-select: none;
    }}
    .chip-check input {{
      position: absolute;
      opacity: 0;
      width: 1px;
      height: 1px;
      margin: 0;
    }}
    .chip-check span {{
      display: inline-flex;
      align-items: center;
      height: 36px;
      padding: 0 14px;
      border-radius: 999px;
      border: 1px solid var(--line);
      background: var(--panel);
      color: var(--ink-2);
      font-size: 13px;
      font-weight: 550;
      transition: background-color .15s ease, border-color .15s ease, color .15s ease;
    }}
    .chip-check:hover span {{
      border-color: var(--line-2);
      color: var(--ink);
    }}
    .chip-check input:checked + span {{
      background: var(--ink);
      border-color: var(--ink);
      color: var(--paper);
    }}
    .chip-check input:focus-visible + span {{
      outline: 2px solid var(--signal);
      outline-offset: 2px;
    }}
    /* Submit */
    .submit-btn {{
      width: 100%;
      height: 50px;
      margin-top: 2px;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 8px;
      border: 0;
      border-radius: 999px;
      background: var(--signal);
      color: var(--on-signal);
      font: inherit;
      font-size: 15.5px;
      font-weight: 700;
      letter-spacing: -0.01em;
      cursor: pointer;
      transition: transform .15s ease, filter .18s ease, opacity .18s ease;
    }}
    .submit-btn:hover {{ filter: brightness(1.04); }}
    .submit-btn:active {{ transform: scale(0.985); }}
    .submit-btn:disabled {{ opacity: 0.65; cursor: not-allowed; }}
    .submit-btn:focus-visible {{
      outline: 2px solid var(--ink);
      outline-offset: 2px;
    }}
    @media (max-width: 520px) {{
      body {{ padding: 12px 10px; }}
      .card {{ padding: 20px 16px 18px; border-radius: 24px; }}
      .two-col, .switch-grid {{ grid-template-columns: 1fr; }}
      .adv-body {{ padding: 2px 12px 14px; }}
      details.adv > summary {{ padding: 12px; }}
    }}
  </style>
</head>
<body>
  <main class="card">
    <header class="topbar">
      <div class="brand">
        {_logo_mark_svg(30)}
        <span class="brand-name">FileCodeBox</span>
        <span class="ver-pill mono">v{escaped_version}</span>
      </div>
      {_theme_toggle_button_html()}
    </header>

    <div class="hero">
      <div class="serial mono">S—00</div>
      <h1>初始化 FileCodeBox</h1>
    </div>

    <form method="post" action="/setup" autocomplete="off" id="setup-form">
      {error_block}
      <div class="alert" id="client-alert" role="alert" hidden></div>

      <div class="field">
        <div class="label-row">
          <label class="lbl" for="site_name">站点名称</label>
        </div>
        <input id="site_name" name="site_name" maxlength="80" value="{escaped_site_name}" placeholder="文件快递柜 - FileCodeBox">
      </div>

      <div class="field">
        <div class="label-row">
          <label class="lbl" for="admin_password">管理员密码</label>
          <button type="button" class="gen-btn" id="gen-pw">
            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <path d="m12 3-1.912 5.813a2 2 0 0 1-1.275 1.275L3 12l5.813 1.912a2 2 0 0 1 1.275 1.275L12 21l1.912-5.813a2 2 0 0 1 1.275-1.275L21 12l-5.813-1.912a2 2 0 0 1-1.275-1.275L12 3Z"/>
            </svg>
            <span id="gen-label">生成强密码</span>
          </button>
        </div>
        <div class="pw-wrap">
          <input id="admin_password" name="admin_password" type="password" minlength="8" autocomplete="new-password" required autofocus placeholder="至少 8 位">
          <button type="button" class="eye-btn" data-target="admin_password" aria-pressed="false" aria-label="显示密码">
            {_eye_icon_svg(False)}{_eye_icon_svg(True)}
          </button>
        </div>
        <div class="strength-row" id="pw-strength" hidden>
          <span class="hint" id="pw-hint"></span>
          <div class="bars" id="pw-bars" data-level="0" aria-hidden="true">
            <span class="bar"></span><span class="bar"></span><span class="bar"></span><span class="bar"></span>
          </div>
        </div>
      </div>

      <div class="field">
        <div class="label-row">
          <label class="lbl" for="confirm_password">确认管理员密码</label>
        </div>
        <div class="pw-wrap">
          <input id="confirm_password" name="confirm_password" type="password" minlength="8" autocomplete="new-password" required placeholder="再次输入">
          <button type="button" class="eye-btn" data-target="confirm_password" aria-pressed="false" aria-label="显示确认密码">
            {_eye_icon_svg(False)}{_eye_icon_svg(True)}
          </button>
        </div>
        <span class="hint" id="confirm-hint"></span>
      </div>

      <details class="adv" id="adv-details"{adv_open_attr}>
        <summary>
          <div class="adv-meta">
            <span class="adv-title">高级限制与策略</span>
            <span class="adv-summary mono" id="adv-summary">{summary_text}</span>
          </div>
          <svg class="adv-chev" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="m6 9 6 6 6-6"/>
          </svg>
        </summary>
        <div class="adv-body">
          <div class="group">
            <div class="group-title">上传与容量</div>
            <div class="two-col">
              <div class="field">
                <label class="lbl" for="upload_size_value">单文件大小限制</label>
                <div class="size-row">
                  <input id="upload_size_value" name="upload_size_value" type="number" min="1" value="{upload_size_value}" class="mono" required>
                  <select id="upload_size_unit" name="upload_size_unit" aria-label="文件大小单位">
                    {size_unit_options}
                  </select>
                </div>
              </div>
              <div class="field">
                <label class="lbl" for="upload_count">上传频率限制</label>
                <div class="rate-row">
                  <div class="affix"><input id="upload_count" name="upload_count" type="number" min="1" value="{upload_count}" class="mono" aria-label="上传次数限制" required><span>次</span></div>
                  <span class="rate-sep">/</span>
                  <div class="affix"><input name="upload_minute" type="number" min="1" value="{upload_minute}" class="mono" aria-label="上传检测窗口分钟" required><span>分</span></div>
                </div>
              </div>
            </div>
            <div class="switch-grid">
              <label class="switch-row">
                <span class="switch-label">允许游客上传</span>
                <span class="switch">
                  <input type="hidden" name="open_upload" value="0">
                  <input type="checkbox" id="open_upload" name="open_upload" value="1"{open_upload_checked}>
                  <span class="switch-track"></span>
                </span>
              </label>
              <label class="switch-row">
                <span class="switch-label">启用分片上传</span>
                <span class="switch">
                  <input type="hidden" name="enable_chunk" value="0">
                  <input type="checkbox" id="enable_chunk" name="enable_chunk" value="1"{chunk_checked}>
                  <span class="switch-track"></span>
                </span>
              </label>
            </div>
          </div>

          <div class="group">
            <div class="group-title">取件与安全限流</div>
            <div class="two-col">
              <div class="field">
                <label class="lbl" for="error_count">取件错误频率</label>
                <div class="rate-row">
                  <div class="affix"><input id="error_count" name="error_count" type="number" min="1" value="{error_count}" class="mono" aria-label="取件错误次数限制" required><span>次</span></div>
                  <span class="rate-sep">/</span>
                  <div class="affix"><input name="error_minute" type="number" min="1" value="{error_minute}" class="mono" aria-label="取件错误检测窗口分钟" required><span>分</span></div>
                </div>
              </div>
              <div class="field">
                <label class="lbl" for="login_count">登录失败频率</label>
                <div class="rate-row">
                  <div class="affix"><input id="login_count" name="login_count" type="number" min="1" value="{login_count}" class="mono" aria-label="登录失败次数限制" required><span>次</span></div>
                  <span class="rate-sep">/</span>
                  <div class="affix"><input name="login_minute" type="number" min="1" value="{login_minute}" class="mono" aria-label="登录失败检测窗口分钟" required><span>分</span></div>
                </div>
              </div>
            </div>
            <div class="two-col">
              <div class="field">
                <label class="lbl" for="save_time_value">最长保存时间</label>
                <div class="size-row">
                  <input id="save_time_value" name="save_time_value" type="number" min="0" value="{save_time_value}" placeholder="0 = 7 天" class="mono" required>
                  <select name="save_time_unit" aria-label="最长保存时间单位">
                    {save_time_unit_options}
                  </select>
                </div>
              </div>
              <div class="field">
                <label class="lbl" for="code_generate_type">提取码类型</label>
                <select id="code_generate_type" name="code_generate_type">
                  {code_type_options}
                </select>
              </div>
            </div>
          </div>

          <div class="group">
            <div class="group-title">过期与文件类型</div>
            <div class="field">
              <span class="lbl">允许的过期方式</span>
              <div class="chips">
                {expire_style_inputs}
              </div>
            </div>
            <div class="field">
              <label class="lbl" for="allowed_file_types">允许文件类型</label>
              <input id="allowed_file_types" name="allowed_file_types" value="{escaped_allowed_types}" class="mono" placeholder="*  .zip  image/*">
            </div>
          </div>
        </div>
      </details>

      <button type="submit" class="submit-btn" id="submit-btn">
        <span>完成初始化</span>
        <svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <path d="M5 12h14m-6-6 6 6-6 6"/>
        </svg>
      </button>
    </form>
  </main>

  <script>
    (function () {{
      var root = document.documentElement;
      var themeBtn = document.getElementById('theme-toggle');
      if (themeBtn) {{
        themeBtn.addEventListener('click', function () {{
          var current = root.getAttribute('data-theme');
          var prefersDark = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches;
          var next = current ? (current === 'dark' ? 'light' : 'dark') : (prefersDark ? 'light' : 'dark');
          root.setAttribute('data-theme', next);
          try {{ localStorage.setItem('fcb_setup_theme', next); }} catch (e) {{}}
        }});
      }}

      document.querySelectorAll('.eye-btn').forEach(function (btn) {{
        btn.addEventListener('click', function () {{
          var input = document.getElementById(btn.getAttribute('data-target'));
          if (!input) return;
          var show = input.type === 'password';
          input.type = show ? 'text' : 'password';
          btn.setAttribute('aria-pressed', show ? 'true' : 'false');
          btn.setAttribute('aria-label', show ? '隐藏密码' : '显示密码');
        }});
      }});

      var pw = document.getElementById('admin_password');
      var cf = document.getElementById('confirm_password');
      var pwStrength = document.getElementById('pw-strength');
      var pwBars = document.getElementById('pw-bars');
      var pwHint = document.getElementById('pw-hint');
      var cfHint = document.getElementById('confirm-hint');
      var genBtn = document.getElementById('gen-pw');
      var genLabel = document.getElementById('gen-label');
      var form = document.getElementById('setup-form');
      var clientAlert = document.getElementById('client-alert');
      var submitBtn = document.getElementById('submit-btn');

      function updateStrength() {{
        var v = pw.value || '';
        if (!v) {{
          pwStrength.hidden = true;
          pwBars.setAttribute('data-level', '0');
          pwHint.className = 'hint';
          pwHint.textContent = '';
          return;
        }}
        pwStrength.hidden = false;
        if (v.length < 8) {{
          pwBars.setAttribute('data-level', '1');
          pwHint.className = 'hint bad';
          pwHint.textContent = '不足 8 位';
          return;
        }}
        var score = 1;
        if (v.length >= 12) score++;
        if (/[a-z]/.test(v) && /[A-Z]/.test(v)) score++;
        if (/[0-9]/.test(v) && /[^A-Za-z0-9]/.test(v)) score++;
        else if (/[0-9]/.test(v) || /[^A-Za-z0-9]/.test(v)) score = Math.min(4, score + 1);
        var map = {{
          1: ['bad', '弱'],
          2: ['warn', '中'],
          3: ['ok', '较强'],
          4: ['ok', '强']
        }};
        var lvl = Math.min(4, Math.max(1, score));
        pwBars.setAttribute('data-level', String(lvl));
        pwHint.className = 'hint ' + map[lvl][0];
        pwHint.textContent = map[lvl][1];
      }}

      function updateMatch() {{
        if (!cf.value) {{
          cfHint.className = 'hint';
          cfHint.textContent = '';
          return;
        }}
        if (pw.value === cf.value) {{
          cfHint.className = 'hint ok';
          cfHint.textContent = '两次密码一致';
        }} else {{
          cfHint.className = 'hint bad';
          cfHint.textContent = '两次输入不一致';
        }}
      }}

      pw.addEventListener('input', function () {{ updateStrength(); updateMatch(); }});
      cf.addEventListener('input', updateMatch);

      if (genBtn && window.crypto && window.crypto.getRandomValues) {{
        genBtn.addEventListener('click', function () {{
          var charset = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789!@#$%&*-_';
          var arr = new Uint32Array(16);
          window.crypto.getRandomValues(arr);
          var out = '';
          for (var i = 0; i < arr.length; i++) out += charset[arr[i] % charset.length];
          pw.value = out;
          cf.value = out;
          pw.type = 'text';
          cf.type = 'text';
          document.querySelectorAll('.eye-btn').forEach(function (b) {{
            b.setAttribute('aria-pressed', 'true');
            b.setAttribute('aria-label', '隐藏密码');
          }});
          updateStrength();
          updateMatch();
          if (navigator.clipboard && window.isSecureContext) {{
            navigator.clipboard.writeText(out).then(function () {{
              genLabel.textContent = '已生成并复制';
              setTimeout(function () {{ genLabel.textContent = '生成强密码'; }}, 2200);
            }}).catch(function () {{
              genLabel.textContent = '已生成';
              setTimeout(function () {{ genLabel.textContent = '生成强密码'; }}, 2000);
            }});
          }} else {{
            genLabel.textContent = '已生成';
            setTimeout(function () {{ genLabel.textContent = '生成强密码'; }}, 2000);
          }}
        }});
      }}

      function updateAdvSummary() {{
        var el = document.getElementById('adv-summary');
        if (!el) return;
        var sz = document.getElementById('upload_size_value').value || '10';
        var unit = document.getElementById('upload_size_unit').value || 'MB';
        var guest = document.getElementById('open_upload').checked ? '允许游客' : '仅管理员';
        var styles = document.querySelectorAll('input[name="expire_style"]:checked').length;
        var codeSel = document.getElementById('code_generate_type');
        var codeLbl = codeSel && codeSel.value === 'number' ? '纯数字' : '随机字符';
        el.textContent = sz + ' ' + unit + ' · ' + guest + ' · ' + styles + ' 种过期 · ' + codeLbl;
      }}

      var adv = document.getElementById('adv-details');
      if (adv) {{
        adv.addEventListener('input', updateAdvSummary);
        adv.addEventListener('change', updateAdvSummary);
      }}

      form.addEventListener('submit', function (e) {{
        clientAlert.hidden = true;
        if (pw.value !== cf.value) {{
          e.preventDefault();
          clientAlert.textContent = '两次输入的管理员密码不一致';
          clientAlert.hidden = false;
          cf.focus();
          return;
        }}
        var checkedStyles = document.querySelectorAll('input[name="expire_style"]:checked').length;
        if (checkedStyles === 0) {{
          e.preventDefault();
          if (adv) adv.open = true;
          clientAlert.textContent = '至少需要选择一种过期方式';
          clientAlert.hidden = false;
          return;
        }}
        submitBtn.disabled = true;
      }});
    }})();
  </script>
</body>
</html>"""


def build_setup_success_page() -> str:
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="refresh" content="2;url=/#/admin">
  <title>初始化完成 · FileCodeBox</title>
  {_theme_init_script()}
  <style>
    {_shared_theme_styles()}
    .card {{
      width: min(100%, 440px);
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 30px;
      padding: 34px 28px 28px;
      text-align: center;
      box-shadow: var(--shadow);
      animation: rise .42s cubic-bezier(0.2, 0.9, 0.1, 1) both;
    }}
    @keyframes rise {{
      from {{ opacity: 0; transform: translateY(10px); }}
      to {{ opacity: 1; transform: translateY(0); }}
    }}
    .brand-center {{
      display: inline-flex;
      align-items: center;
      gap: 9px;
      margin-bottom: 24px;
      font-size: 14px;
      font-weight: 700;
      color: var(--ink-2);
    }}
    .ok-badge {{
      width: 56px;
      height: 56px;
      margin: 0 auto 18px;
      display: grid;
      place-items: center;
      border-radius: 999px;
      background: color-mix(in oklab, var(--ok) 14%, transparent);
      color: var(--ok);
    }}
    h1 {{
      margin: 0;
      font-size: 26px;
      letter-spacing: -0.025em;
      font-weight: 700;
    }}
    p {{
      margin: 10px 0 22px;
      color: var(--ink-2);
      font-size: 14px;
      line-height: 1.6;
    }}
    .progress {{
      height: 3px;
      border-radius: 999px;
      background: var(--sunk);
      overflow: hidden;
      margin-bottom: 22px;
    }}
    .progress span {{
      display: block;
      height: 100%;
      width: 100%;
      background: var(--signal);
      transform-origin: left center;
      animation: countdown 2s linear forwards;
    }}
    @keyframes countdown {{
      from {{ transform: scaleX(0); }}
      to {{ transform: scaleX(1); }}
    }}
    .actions {{
      display: flex;
      flex-direction: column;
      gap: 10px;
    }}
    .btn-primary {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 8px;
      height: 46px;
      border-radius: 999px;
      background: var(--signal);
      color: var(--on-signal);
      text-decoration: none;
      font-size: 15px;
      font-weight: 700;
      transition: filter .15s ease;
    }}
    .btn-primary:hover {{ filter: brightness(1.04); }}
    .btn-ghost {{
      display: inline-flex;
      align-items: center;
      justify-content: center;
      height: 40px;
      border-radius: 999px;
      color: var(--ink-2);
      text-decoration: none;
      font-size: 13.5px;
      font-weight: 600;
      transition: background-color .15s ease, color .15s ease;
    }}
    .btn-ghost:hover {{ background: var(--sunk); color: var(--ink); }}
  </style>
</head>
<body>
  <main class="card">
    <div class="brand-center">{_logo_mark_svg(24)}<span>FileCodeBox</span></div>
    <div class="ok-badge" aria-hidden="true">
      <svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">
        <path d="M20 6 9 17l-5-5"/>
      </svg>
    </div>
    <h1>初始化完成</h1>
    <p>正在前往后台…</p>
    <div class="progress" aria-hidden="true"><span></span></div>
    <div class="actions">
      <a href="/#/admin" class="btn-primary">
        <span>进入管理后台</span>
        <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <path d="M5 12h14m-6-6 6 6-6 6"/>
        </svg>
      </a>
      <a href="/" class="btn-ghost">返回前台</a>
    </div>
  </main>
</body>
</html>"""


def setup_response(content: str, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(
        content=content,
        status_code=status_code,
        media_type="text/html",
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
            "Referrer-Policy": "no-referrer",
        },
    )


def is_setup_path(path: str) -> bool:
    return path.rstrip("/") == "/setup"


def wants_html_response(request: Request) -> bool:
    if request.method not in {"GET", "HEAD"}:
        return False
    accept = request.headers.get("accept", "")
    return not accept or "text/html" in accept or "*/*" in accept


async def read_setup_payload(request: Request) -> dict:
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        data = await request.json()
        return data if isinstance(data, dict) else {}

    body = (await request.body()).decode("utf-8")
    return {
        key: values if len(values) > 1 else values[-1]
        for key, values in parse_qs(body).items()
    }
