from __future__ import annotations

import cgi
import html
import json
import re
import shutil
import subprocess
import sys
import threading
import traceback
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from pathlib import Path, PurePosixPath
from http.cookiejar import CookieJar
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, quote, urlparse
from urllib.request import HTTPCookieProcessor, Request, build_opener


ROOT = Path(__file__).resolve().parents[1]
UPLOADS = ROOT / "tmp" / "comprehensive_uploads"
sys.path.insert(0, str(ROOT / "work"))

import credit_local_server as credit
import financial_local_server as financial
import flow_local_server as flow


JOBS: dict[str, dict] = {}
JOBS_LOCK = threading.Lock()
FLOW_EXTS = {".xlsx", ".xls", ".csv"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tif", ".tiff"}
SUPPORTED_EXTS = FLOW_EXTS | IMAGE_EXTS | {".pdf"}
CREDIT_NAME_RE = re.compile(r"征信|信用报告|信用信息报告|人行报告")
FLOW_NAME_RE = re.compile(r"流水|交易明细|历史明细|账户明细|微信支付|支付宝|对账单|银行明细")
OTHER_NAME_RE = re.compile(r"模板|资产负债|利润表|损益表|财务报表|科目余额|纳税申报|营业执照|合同|申请表")
FINANCIAL_NAME_RE = re.compile(r"资产负债|利润表|损益表|现金流量表|财务报表|科目余额|纳税申报|财务数据")
CREDIT_CONTENT_RE = re.compile(r"征信中心|个人信用报告|企业信用报告|信用报告（本?版）?|信用信息报告")
FLOW_CONTENT_RE = re.compile(r"交易明细|账户明细|交易流水|历史明细|交易查询|对账单|借方|贷方|收支明细|交易日期")
QCC_MCP_URL = "https://agent.qcc.com/mcp/company/stream"
QCC_KEYCHAIN_SERVICE = "HaerveuAnalysis.QCCAgentAPIKey"
QCC_MCP_LABEL = "企查查智能体企业数据（本机 SVIP/MCP 授权）"
QCC_MCP_PROTOCOL = "2025-03-26"
QCC_MCP_SERVERS = {
    "company": "https://agent.qcc.com/mcp/company/stream",
    "risk": "https://agent.qcc.com/mcp/risk/stream",
    "ipr": "https://agent.qcc.com/mcp/ipr/stream",
}
QCC_DOSSIER_QUERIES = {
    "changes": {"title": "工商变更记录", "server": "company", "tool": "get_change_records"},
    "case_filings": {"title": "立案信息", "server": "risk", "tool": "get_case_filing_info"},
    "hearings": {"title": "开庭公告", "server": "risk", "tool": "get_hearing_notice"},
    "patents": {"title": "专利情况", "server": "ipr", "tool": "get_patent_info"},
}


def set_job(job_id: str, **updates) -> None:
    with JOBS_LOCK:
        JOBS.setdefault(job_id, {}).update(updates)


def get_job(job_id: str) -> dict:
    with JOBS_LOCK:
        return dict(JOBS.get(job_id) or {})


def normalize_text(value) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()


def money(value) -> str:
    try:
        return f"{float(value or 0):,.2f}"
    except Exception:
        return "0.00"


def number(value, default: float = 0.0) -> float:
    """Convert common Chinese amount input to a float without treating invalid text as money."""
    if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
        return float(value)
    text = normalize_text(value).replace(",", "").replace("，", "").replace("¥", "").replace("￥", "")
    if not text or text in {"-", "--", "—", "/"}:
        return default
    try:
        return float(text)
    except (TypeError, ValueError):
        return default


def normalize_enterprise_data(value) -> dict:
    """Normalize company facts returned by an approved enterprise-data provider.

    Keep credentials and raw provider payloads out of the analysis result so a
    local report can be safely exported or committed without exposing keys.
    """
    raw = value if isinstance(value, dict) else {}
    source = normalize_text(raw.get("source"))
    status = normalize_text(raw.get("operating_status") or raw.get("status"))
    return {
        "source": source,
        "queried_at": normalize_text(raw.get("queried_at")),
        "company_name": normalize_text(raw.get("company_name")),
        "legal_representative": normalize_text(raw.get("legal_representative")),
        "credit_code": normalize_text(raw.get("credit_code")),
        "registration_number": normalize_text(raw.get("registration_number")),
        "operating_status": status,
        "registered_capital": normalize_text(raw.get("registered_capital")),
        "established_date": normalize_text(raw.get("established_date")),
        "business_term": normalize_text(raw.get("business_term")),
        "company_type": normalize_text(raw.get("company_type")),
        "industry": normalize_text(raw.get("industry")),
        "registered_address": normalize_text(raw.get("registered_address")),
        "business_scope": normalize_text(raw.get("business_scope")),
    }


def normalize_underwriting_profile(value) -> dict:
    """Keep user-entered underwriting context explicit and safe for use in a local report."""
    raw = value if isinstance(value, dict) else {}
    borrower_type = normalize_text(raw.get("borrower_type"))
    if borrower_type not in {"enterprise", "personal"}:
        borrower_type = "enterprise"
    enterprise_data = normalize_enterprise_data(raw.get("enterprise_data"))
    enterprise_dossier = normalize_enterprise_dossier(raw.get("enterprise_dossier"))
    return {
        "borrower_type": borrower_type,
        "subject_name": normalize_text(raw.get("subject_name")),
        "industry": normalize_text(raw.get("industry")),
        "business_scope": normalize_text(raw.get("business_scope")),
        "business_description": normalize_text(raw.get("business_description")),
        "target_loan_amount": max(0.0, number(raw.get("target_loan_amount"))),
        "target_loan_term": max(0, min(360, int(number(raw.get("target_loan_term"), 12) or 0))),
        "existing_monthly_payment": max(0.0, number(raw.get("existing_monthly_payment"))),
        "enterprise_data": enterprise_data,
        "enterprise_dossier": enterprise_dossier,
    }


def _qcc_value(raw: dict, *keys) -> str:
    for key in keys:
        value = raw.get(key)
        if value not in (None, "", [], {}):
            if isinstance(value, (list, tuple)):
                return "、".join(normalize_text(item) for item in value if normalize_text(item))
            return normalize_text(value)
    return ""


def qcc_mcp_api_key() -> str:
    """Load only the local QCC MCP credential from macOS Keychain.

    The key is deliberately neither held in source code nor returned to the
    web page, uploaded files, local reports, exports, or GitHub.
    """
    try:
        completed = subprocess.run(
            ["security", "find-generic-password", "-s", QCC_KEYCHAIN_SERVICE, "-w"],
            check=True,
            capture_output=True,
            text=True,
            timeout=8,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("未检测到本机企查查授权。请在本机完成企查查 MCP 授权后重试。") from exc
    key = normalize_text(completed.stdout)
    key = re.sub(r"^Bearer\s+", "", key, flags=re.I)
    if not key:
        raise RuntimeError("未检测到本机企查查授权。请重新完成企查查 MCP 授权后重试。")
    return key


def parse_sse_payload(raw: str) -> list[dict]:
    """Extract JSON-RPC packets from a Streamable HTTP / SSE MCP response."""
    packets: list[dict] = []
    data_lines: list[str] = []
    for line in raw.replace("\r\n", "\n").split("\n") + [""]:
        if line.startswith("data:"):
            data_lines.append(line[5:].strip())
            continue
        if line.strip():
            continue
        if not data_lines:
            continue
        payload = "\n".join(data_lines)
        data_lines = []
        try:
            parsed = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            packets.append(parsed)
    return packets


def qcc_mcp_post(opener, api_key: str, payload: dict, endpoint: str = QCC_MCP_URL) -> dict:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = Request(
        endpoint,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        },
    )
    try:
        with opener.open(request, timeout=30) as response:
            raw = response.read().decode("utf-8", errors="replace")
    except HTTPError as exc:
        if exc.code in {401, 403}:
            raise RuntimeError("企查查授权已失效或没有企业数据权限，请重新完成本机 MCP 授权。") from exc
        raise RuntimeError(f"企查查企业数据服务暂时不可用（HTTP {exc.code}）。") from exc
    except URLError as exc:
        raise RuntimeError("暂时无法连接企查查企业数据服务，请检查网络后重试。") from exc
    except OSError as exc:
        raise RuntimeError("企查查企业数据服务响应读取失败，请稍后重试。") from exc
    packets = parse_sse_payload(raw)
    if not packets:
        return {}
    packet = next((item for item in packets if item.get("id") == payload.get("id")), packets[-1])
    if packet.get("error"):
        message = normalize_text((packet.get("error") or {}).get("message"))
        raise RuntimeError(f"企查查企业数据服务返回异常{f'：{message}' if message else ''}。")
    return packet


def qcc_mcp_tool_call(api_key: str, server: str, tool: str, arguments: dict) -> dict:
    """Call one official QCC MCP tool in an isolated, short-lived session."""
    endpoint = QCC_MCP_SERVERS.get(server)
    if not endpoint:
        raise ValueError("未配置该企查查企业数据服务。")
    opener = build_opener(HTTPCookieProcessor(CookieJar()))
    qcc_mcp_post(
        opener,
        api_key,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": QCC_MCP_PROTOCOL,
                "capabilities": {},
                "clientInfo": {"name": "credit-flow-local-platform", "version": "1.1"},
            },
        },
        endpoint,
    )
    qcc_mcp_post(opener, api_key, {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}, endpoint)
    response = qcc_mcp_post(
        opener,
        api_key,
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool, "arguments": arguments}},
        endpoint,
    )
    content = ((response.get("result") or {}).get("content") or []) if isinstance(response, dict) else []
    text_item = next((item.get("text") for item in content if isinstance(item, dict) and item.get("type") == "text"), "")
    return _qcc_json_text(text_item)


def qcc_mcp_status() -> dict:
    """Report local authorization presence without exposing credential material."""
    try:
        qcc_mcp_api_key()
    except RuntimeError as exc:
        return {"authorized": False, "message": str(exc), "provider": QCC_MCP_LABEL}
    return {
        "authorized": True,
        "message": "已授权：将使用本机企查查 SVIP/MCP 企业数据权益读取工商、变更、涉诉、开庭及专利信息。",
        "provider": QCC_MCP_LABEL,
    }


def _qcc_json_text(value) -> dict:
    text = normalize_text(value)
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I)
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise RuntimeError("企查查企业数据返回格式无法识别，本次未导入。") from exc
    if not isinstance(parsed, dict):
        raise RuntimeError("企查查企业数据未返回企业资料，本次未导入。")
    return parsed


def fetch_qcc_basic_company(company_name: str) -> dict:
    """Read enterprise registration data through the user-authorized QCC MCP.

    Every invocation builds its own MCP session.  This does not use, import, or
    copy any browser login cookies; it uses only the existing Keychain-backed
    MCP credential that the user has separately authorized on this Mac.
    """
    company_name = normalize_text(company_name)
    if not company_name:
        raise ValueError("请先填写企业名称。")
    api_key = qcc_mcp_api_key()
    result = qcc_mcp_tool_call(api_key, "company", "get_company_registration_info", {"searchKey": company_name})
    industry = result.get("国标行业")
    if isinstance(industry, dict):
        industry = " / ".join(
            normalize_text(industry.get(key)) for key in ("门类", "大类", "中类", "小类") if normalize_text(industry.get(key))
        )

    data = {
        "source": QCC_MCP_LABEL,
        "queried_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "company_name": _qcc_value(result, "企业名称"),
        "legal_representative": _qcc_value(result, "法定代表人"),
        "credit_code": _qcc_value(result, "统一社会信用代码", "纳税人识别号"),
        "registration_number": _qcc_value(result, "工商注册号"),
        "operating_status": _qcc_value(result, "登记状态"),
        "registered_capital": _qcc_value(result, "注册资本"),
        "established_date": _qcc_value(result, "成立日期"),
        "business_term": _qcc_value(result, "营业期限"),
        "company_type": _qcc_value(result, "企业类型"),
        "industry": normalize_text(industry),
        "registered_address": _qcc_value(result, "注册地址"),
        "business_scope": _qcc_value(result, "经营范围"),
    }
    normalized = normalize_enterprise_data(data)
    if not normalized["company_name"]:
        raise RuntimeError("企查查返回结果缺少企业名称，本次未导入。")
    return normalized


def _qcc_public_value(value, depth: int = 0):
    """Keep only bounded, report-safe public values from a QCC tool response."""
    if depth >= 3:
        return normalize_text(value)
    if isinstance(value, dict):
        return {normalize_text(key): _qcc_public_value(item, depth + 1) for key, item in list(value.items())[:30] if normalize_text(key)}
    if isinstance(value, (list, tuple)):
        return [_qcc_public_value(item, depth + 1) for item in list(value)[:60]]
    return normalize_text(value)


def _qcc_section_from_result(title: str, value: dict) -> dict:
    raw = value if isinstance(value, dict) else {}
    summary = _qcc_value(raw, "摘要", "说明", "风险提示", "查询结果")
    list_items = [(name, item) for name, item in raw.items() if isinstance(item, list)]
    record_label, records = (list_items[0] if list_items else ("记录", []))
    return {
        "title": title,
        "record_label": normalize_text(record_label) or "记录",
        "summary": summary,
        "records": [_qcc_public_value(item) for item in list(records)[:60]],
        "error": "",
    }


def normalize_enterprise_dossier(value) -> dict:
    """Normalize QCC diligence sections while never carrying credentials forward."""
    raw = value if isinstance(value, dict) else {}
    has_query = bool(normalize_text(raw.get("source")) or normalize_text(raw.get("queried_at")))
    sections = {}
    for key, definition in QCC_DOSSIER_QUERIES.items():
        incoming = raw.get(key) if isinstance(raw.get(key), dict) else {}
        records = incoming.get("records") if isinstance(incoming.get("records"), list) else []
        sections[key] = {
            "title": definition["title"],
            "record_label": normalize_text(incoming.get("record_label")) or "记录",
            "summary": normalize_text(incoming.get("summary")),
            "records": [_qcc_public_value(item) for item in records[:60]],
            "error": normalize_text(incoming.get("error")) or ("" if has_query else "未读取"),
        }
    return {
        "source": normalize_text(raw.get("source")),
        "queried_at": normalize_text(raw.get("queried_at")),
        "sections": sections,
    }


def fetch_qcc_enterprise_dossier(company_name: str) -> tuple[dict, dict]:
    """Read basic registration and four requested diligence sections together.

    Each QCC MCP service receives its own short session. A failure in one
    extended section does not discard successfully returned basic registration
    information or the other sections.
    """
    company_name = normalize_text(company_name)
    if not company_name:
        raise ValueError("请先填写企业名称。")
    api_key = qcc_mcp_api_key()
    tasks = {
        "basic": ("company", "get_company_registration_info", "企业工商信息"),
        **{key: (value["server"], value["tool"], value["title"]) for key, value in QCC_DOSSIER_QUERIES.items()},
    }
    results: dict[str, dict] = {}
    errors: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=len(tasks)) as executor:
        futures = {
            executor.submit(qcc_mcp_tool_call, api_key, server, tool, {"searchKey": company_name}): (key, title)
            for key, (server, tool, title) in tasks.items()
        }
        for future in as_completed(futures):
            key, title = futures[future]
            try:
                results[key] = future.result()
            except Exception as exc:
                errors[key] = f"{title}读取失败：{normalize_text(exc)}"
    if "basic" not in results:
        raise RuntimeError(errors.get("basic") or "企查查企业工商信息读取失败。")

    base = results["basic"]
    industry = base.get("国标行业")
    if isinstance(industry, dict):
        industry = " / ".join(
            normalize_text(industry.get(key)) for key in ("门类", "大类", "中类", "小类") if normalize_text(industry.get(key))
        )
    enterprise_data = normalize_enterprise_data({
        "source": QCC_MCP_LABEL,
        "queried_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "company_name": _qcc_value(base, "企业名称"),
        "legal_representative": _qcc_value(base, "法定代表人"),
        "credit_code": _qcc_value(base, "统一社会信用代码", "纳税人识别号"),
        "registration_number": _qcc_value(base, "工商注册号"),
        "operating_status": _qcc_value(base, "登记状态"),
        "registered_capital": _qcc_value(base, "注册资本"),
        "established_date": _qcc_value(base, "成立日期"),
        "business_term": _qcc_value(base, "营业期限"),
        "company_type": _qcc_value(base, "企业类型"),
        "industry": normalize_text(industry),
        "registered_address": _qcc_value(base, "注册地址"),
        "business_scope": _qcc_value(base, "经营范围"),
    })
    if not enterprise_data["company_name"]:
        raise RuntimeError("企查查返回结果缺少企业名称，本次未导入。")

    dossier = {"source": QCC_MCP_LABEL, "queried_at": enterprise_data["queried_at"]}
    for key, definition in QCC_DOSSIER_QUERIES.items():
        if key in results:
            dossier[key] = _qcc_section_from_result(definition["title"], results[key])
        else:
            dossier[key] = {"title": definition["title"], "record_label": "记录", "summary": "", "records": [], "error": errors.get(key, "未返回数据")}
    return enterprise_data, normalize_enterprise_dossier(dossier)


def quick_classify_pdf_content(path: Path) -> str:
    """Use the first two PDF pages only when its name is ambiguous; never force OCR here."""
    try:
        text, _ = flow.extract_pdf_quick_text(path, passwords=[""], max_pages=2)
    except Exception:
        return ""
    compact = normalize_text(text)
    if CREDIT_CONTENT_RE.search(compact):
        return "credit"
    if FLOW_CONTENT_RE.search(compact):
        return "flow"
    return ""


def safe_filename(value: str) -> str:
    text = re.sub(r'[\\/:*?"<>|\s]+', "_", normalize_text(value) or "客户综合分析报告").strip("_")
    return text[:80] or "客户综合分析报告"


def classify_file(path: Path, original_name: str) -> tuple[str, str]:
    suffix = path.suffix.lower()
    name = original_name or path.name
    if suffix not in SUPPORTED_EXTS:
        return "other", "不支持的文件类型"
    if re.search(r"综合分析报告|征信评估报告|流水统计报告", name):
        return "other", "疑似已生成的报告文件"
    if FINANCIAL_NAME_RE.search(name) and not FLOW_NAME_RE.search(name):
        return "financial", "文件名识别为财务报表/纳税资料"
    if OTHER_NAME_RE.search(name) and not FLOW_NAME_RE.search(name):
        return "other", "识别为辅助资料，不纳入本次自动统计"
    if suffix in FLOW_EXTS:
        return "flow", "表格文件按流水处理"
    if CREDIT_NAME_RE.search(name):
        return "credit", "文件名识别为征信"
    if FLOW_NAME_RE.search(name):
        return "flow", "文件名识别为流水"
    if suffix == ".pdf":
        content_category = quick_classify_pdf_content(path)
        if content_category == "credit":
            return "credit", "文件名不明确，已由 PDF 首页内容识别为征信"
        if content_category == "flow":
            return "flow", "文件名不明确，已由 PDF 首页内容识别为流水"
        return "other", "文件名和 PDF 首页内容均未确认是征信或流水，已跳过"
    if suffix in IMAGE_EXTS:
        return "other", "图片文件名未注明征信或流水，未读取内容"
    return "other", "无法分类"


def prepare_credit_pdf(path: Path, passwords: list[str], target_dir: Path) -> Path:
    if path.suffix.lower() != ".pdf":
        return path
    try:
        from pypdf import PdfReader, PdfWriter

        reader = PdfReader(str(path))
        if not reader.is_encrypted:
            return path
        unlocked = False
        for password in passwords or [""]:
            try:
                if reader.decrypt(password or ""):
                    unlocked = True
                    break
            except Exception:
                continue
        if not unlocked:
            raise ValueError(f"{path.name} 需要正确的 PDF 密码。")
        target = target_dir / f"{path.stem}-已解密.pdf"
        writer = PdfWriter()
        for page in reader.pages:
            writer.add_page(page)
        with target.open("wb") as handle:
            writer.write(handle)
        return target
    except ValueError:
        raise
    except Exception:
        return path


def source_filename(value: str) -> str:
    return normalize_text(value).split(" / ", 1)[0]


def rewrite_flow_sources(result: dict, saved_name: str, original_name: str) -> None:
    result["filename"] = original_name
    for txn in result.get("transactions") or []:
        source = normalize_text(txn.get("source"))
        if source == saved_name:
            txn["source"] = original_name
        elif source.startswith(saved_name + " / "):
            txn["source"] = original_name + source[len(saved_name) :]


def flow_monthly(transactions: list[dict]) -> list[dict]:
    months: dict[str, dict] = defaultdict(lambda: {"income": 0.0, "expense": 0.0, "count": 0})
    for txn in transactions:
        if txn.get("default_excluded"):
            continue
        month = txn.get("month") or "未识别日期"
        months[month]["income"] += float(txn.get("income") or 0)
        months[month]["expense"] += float(txn.get("expense") or 0)
        months[month]["count"] += 1
    return [
        {"month": key, "income": round(value["income"], 2), "expense": round(value["expense"], 2), "count": value["count"]}
        for key, value in sorted(months.items())
    ]


def flow_accounts(transactions: list[dict]) -> list[dict]:
    accounts: dict[str, dict] = defaultdict(lambda: {"income": 0.0, "expense": 0.0, "count": 0, "months": set(), "files": set()})
    for txn in transactions:
        if txn.get("default_excluded"):
            continue
        account = txn.get("account") or "未识别账户"
        item = accounts[account]
        item["income"] += float(txn.get("income") or 0)
        item["expense"] += float(txn.get("expense") or 0)
        item["count"] += 1
        item["months"].add(txn.get("month") or "未识别日期")
        item["files"].add(source_filename(txn.get("source") or ""))
    result = []
    for account, item in accounts.items():
        result.append({
            "account": account,
            "income": round(item["income"], 2),
            "expense": round(item["expense"], 2),
            "count": item["count"],
            "month_count": len(item["months"]),
            "file_count": len(item["files"]),
        })
    return sorted(result, key=lambda item: item["income"], reverse=True)


def top_counterparties(transactions: list[dict], limit: int = 20) -> list[dict]:
    grouped: dict[str, dict] = defaultdict(lambda: {"income": 0.0, "expense": 0.0, "count": 0})
    for txn in transactions:
        if txn.get("default_excluded"):
            continue
        name = txn.get("counterparty") or "未识别"
        grouped[name]["income"] += float(txn.get("income") or 0)
        grouped[name]["expense"] += float(txn.get("expense") or 0)
        grouped[name]["count"] += 1
    rows = [{"name": key, **value} for key, value in grouped.items()]
    return sorted(rows, key=lambda item: item["income"], reverse=True)[:limit]


def flow_recognition_quality(file_item: dict, transactions: list[dict]) -> dict:
    """A transparent quality signal. It is deliberately not presented as an OCR accuracy rate."""
    total = len(transactions)
    source_mode = normalize_text(file_item.get("source_mode"))
    if not total:
        return {
            "grade": "低", "score": 0, "review_required": True,
            "sample_count": 0,
            "reason": "未提取到交易明细，不能用于自动统计。",
        }
    date_count = sum(bool(re.match(r"^20\d{2}-\d{2}-\d{2}$", normalize_text(item.get("date")))) for item in transactions)
    amount_count = sum(number(item.get("income")) > 0 or number(item.get("expense")) > 0 or number(item.get("other_amount")) > 0 for item in transactions)
    counterparty_count = sum(normalize_text(item.get("counterparty")) not in {"", "未识别"} for item in transactions)
    account_count = sum(normalize_text(item.get("account")) not in {"", "未识别账户"} for item in transactions)
    date_rate = date_count / total
    amount_rate = amount_count / total
    counterparty_rate = counterparty_count / total
    account_rate = account_count / total
    score = round(date_rate * 35 + amount_rate * 30 + counterparty_rate * 20 + account_rate * 10 + (0 if "OCR" in source_mode else 5))
    grade = "高" if score >= 85 else "中" if score >= 60 else "低"
    reasons = [
        f"交易 {total} 笔；日期完整 {date_count}/{total}，金额完整 {amount_count}/{total}",
        f"交易对象完整 {counterparty_count}/{total}，账户完整 {account_count}/{total}",
    ]
    if "OCR" in source_mode:
        reasons.append("本文件经 OCR 识别，建议优先抽查金额、日期和交易对象。")
    elif score < 85:
        reasons.append("虽非 OCR 文件，但存在关键字段缺失，建议抽查原件。")
    else:
        reasons.append("结构字段较完整，仍建议对大额和异常交易抽查原件。")
    return {
        "grade": grade,
        "score": score,
        "review_required": grade != "高" or "OCR" in source_mode,
        "sample_count": min(total, max(3, int(round(total * 0.05)))),
        "reason": "；".join(reasons),
    }


def credit_recognition_quality(item: dict) -> dict:
    summary = credit.result_summary(item)
    source_mode = normalize_text(summary.get("source_mode") or item.get("source_mode"))
    fields = [summary.get("name"), summary.get("type"), summary.get("report_date")]
    filled = sum(bool(normalize_text(value)) for value in fields)
    score = filled * 25 + (15 if summary.get("loan_count") is not None else 0) + (10 if "OCR" not in source_mode else 0)
    grade = "高" if score >= 90 else "中" if score >= 60 else "低"
    reasons = [f"主体、报告类型、报告日期已识别 {filled}/3 项。"]
    if "OCR" in source_mode:
        reasons.append("来源为 OCR，负债、信用卡和逾期字段应与原件逐项抽查。")
    elif filled < 3:
        reasons.append("关键封面字段不完整，应核对原件。")
    else:
        reasons.append("基础字段齐全，仍建议复核负债余额、授信额度和逾期记录。")
    return {"grade": grade, "score": score, "review_required": grade != "高" or "OCR" in source_mode, "reason": "；".join(reasons)}


def extract_financial_snapshot(financial_result: dict | None) -> dict:
    """Pull only auditable, labelled values from the financial module's export block."""
    snapshot = {"period": "未识别", "revenue": None, "net_profit": None, "risk": "资料不足", "recognized": 0, "period_count": 0}
    if not financial_result:
        return snapshot
    snapshot.update({
        "risk": financial_result.get("risk") or snapshot["risk"],
        "recognized": int((financial_result.get("metrics") or {}).get("recognized") or 0),
        "period_count": int((financial_result.get("metrics") or {}).get("period_count") or 0),
        "period": financial_result.get("latest_period") or snapshot["period"],
    })
    for block in financial_result.get("export_blocks") or []:
        if block.get("title") != "多期间财务趋势":
            continue
        rows = block.get("rows") or []
        if rows:
            row = rows[-1]
            snapshot["period"] = row[0] or snapshot["period"]
            snapshot["revenue"] = number(row[2], None)
            snapshot["net_profit"] = number(row[4], None)
        break
    return snapshot


def build_underwriting_assessment(
    profile: dict,
    credit_count: int,
    flow_file_count: int,
    financial_file_count: int,
    monthly: list[dict],
    counterparties: list[dict],
    valid_income: float,
    valid_expense: float,
    loan_balance: float,
    card_used: float,
    guarantee_balance: float,
    overdue_total: float,
    high_risk_count: int,
    flow_quality_rows: list[dict],
    financial_snapshot: dict,
) -> dict:
    active_months = sum(1 for item in monthly if item.get("count"))
    avg_income = valid_income / active_months if active_months else 0
    avg_expense = valid_expense / active_months if active_months else 0
    nets = [float(item.get("income") or 0) - float(item.get("expense") or 0) for item in monthly if item.get("count")]
    avg_net = sum(nets) / len(nets) if nets else 0
    if avg_income and len(monthly) >= 2:
        variance = sum((float(item.get("income") or 0) - avg_income) ** 2 for item in monthly) / len(monthly)
        income_cv = (variance ** 0.5) / avg_income
    else:
        income_cv = None
    top_share = (float(counterparties[0].get("income") or 0) / valid_income) if counterparties and valid_income else None
    low_quality = [item for item in flow_quality_rows if item.get("quality", {}).get("grade") == "低"]
    review_quality = [item for item in flow_quality_rows if item.get("quality", {}).get("review_required")]

    target = number(profile.get("target_loan_amount"))
    term = int(profile.get("target_loan_term") or 0)
    existing_payment = number(profile.get("existing_monthly_payment"))
    simplified_monthly_principal = target / term if target and term else None
    conservative_cash_for_debt = max(0.0, avg_net * 0.5 - existing_payment)
    coverage = (conservative_cash_for_debt / simplified_monthly_principal) if simplified_monthly_principal else None

    materials = []
    if not profile.get("business_scope") and not profile.get("business_description"):
        materials.append("补充营业执照经营范围及实际经营模式（产品、上下游、账期、结算方式、淡旺季）。")
    if credit_count == 0:
        materials.append("补充实际控制人、核心关联人及企业的最新版征信。")
    if flow_file_count == 0:
        materials.append("补充覆盖近 6–12 个月的主要结算账户流水。")
    if financial_file_count == 0:
        materials.append("补充近两年及近期资产负债表、利润表、现金流量表或纳税资料，用于核验报表收入与回款。")
    if low_quality:
        materials.append("对识别质量偏低的流水补充原始电子版或导出 Excel，并人工逐笔抽查。")
    if overdue_total or high_risk_count:
        materials.append("补充逾期/高风险征信账户的结清证明、还款说明及当前负债清单。")
    if guarantee_balance:
        materials.append("补充对外担保、共同借款及实际代偿责任说明。")
    if not materials:
        materials.append("建议补充主要客户/供应商合同、订单或发票，与流水大额交易进行交叉验证。")

    findings = []
    if overdue_total or high_risk_count:
        findings.append("征信存在逾期或高风险提示，应先完成负债真实性和还款状态核验。")
    if credit_count == 0 or flow_file_count == 0:
        findings.append("征信或流水资料缺失，暂不具备形成完整授信判断的基础。")
    if low_quality:
        findings.append(f"{len(low_quality)} 份流水识别质量偏低，不能直接作为授信测算依据。")
    elif review_quality:
        findings.append(f"{len(review_quality)} 份流水建议按抽样数量回看原件后再纳入判断。")
    if active_months and active_months < 3:
        findings.append("有效流水月份不足 3 个月，难以判断经营稳定性。")
    if income_cv is not None and income_cv > 0.8:
        findings.append(f"月度收入波动较大（波动系数 {income_cv:.0%}），需结合行业淡旺季、订单和回款周期解释。")
    if top_share is not None and top_share > 0.5:
        findings.append(f"第一大交易对象收入占比 {top_share:.0%}，需核实客户集中度和可持续性。")
    if financial_file_count and financial_snapshot.get("recognized", 0) < 4:
        findings.append("财务报表识别到的核心科目较少，建议优先上传原始 Excel 或完整三表。")
    if coverage is not None and coverage < 1:
        findings.append("按保守净现金流的简化压力测算，拟融资月度本金覆盖不足，需谨慎核定期限和额度。")
    if not findings:
        findings.append("当前未触发重大自动预警；仍须核验资金用途、交易真实性、负债和关联交易。")

    if credit_count == 0 or flow_file_count == 0 or low_quality:
        decision = "补充资料后预审"
    elif overdue_total or high_risk_count:
        decision = "需人工复核后预审"
    elif coverage is not None and coverage < 1:
        decision = "偿债压力偏高，建议谨慎预审"
    else:
        decision = "可进入人工预审"
    return {
        "decision": decision,
        "active_months": active_months,
        "avg_income": round(avg_income, 2),
        "avg_expense": round(avg_expense, 2),
        "avg_net": round(avg_net, 2),
        "income_cv": income_cv,
        "top_share": top_share,
        "identified_debt": round(loan_balance + card_used, 2),
        "guarantee_balance": round(guarantee_balance, 2),
        "target_loan_amount": target,
        "target_loan_term": term,
        "simplified_monthly_principal": round(simplified_monthly_principal, 2) if simplified_monthly_principal is not None else None,
        "conservative_cash_for_debt": round(conservative_cash_for_debt, 2),
        "coverage": round(coverage, 2) if coverage is not None else None,
        "findings": findings,
        "materials": materials,
    }


def table_block(title: str, headers: list[str], rows: list[list]) -> dict:
    return {"title": title, "headers": headers, "rows": rows or [["无数据"] + [""] * (len(headers) - 1)]}


def qcc_public_display(value) -> str:
    if isinstance(value, dict):
        return "；".join(f"{normalize_text(key)}：{qcc_public_display(item)}" for key, item in value.items() if normalize_text(key))
    if isinstance(value, (list, tuple)):
        return "；".join(qcc_public_display(item) for item in value if qcc_public_display(item))
    return normalize_text(value)


def qcc_dossier_rows(section: dict) -> list[list]:
    if section.get("error"):
        return [["读取状态", section["error"]]]
    rows = []
    if section.get("summary"):
        rows.append(["摘要", section["summary"]])
    records = section.get("records") or []
    if not records:
        rows.append(["查询结果", "未返回相关记录"])
    else:
        for idx, item in enumerate(records, start=1):
            rows.append([f"{section.get('record_label') or '记录'} {idx}", qcc_public_display(item) or "—"])
    return rows


def build_comprehensive_result(
    folder_name: str,
    file_records: list[dict],
    credit_results: list[dict],
    flow_response: dict,
    errors: list[dict],
    profile: dict | None = None,
    financial_result: dict | None = None,
) -> dict:
    profile = normalize_underwriting_profile(profile)
    enterprise_data = profile.get("enterprise_data") or normalize_enterprise_data({})
    enterprise_dossier = profile.get("enterprise_dossier") or normalize_enterprise_dossier({})
    credit_summaries = [credit.result_summary(item) for item in credit_results]
    transactions = list(flow_response.get("transactions") or [])
    monthly = flow_monthly(transactions)
    accounts = flow_accounts(transactions)
    counterparties = top_counterparties(transactions)
    valid_income = round(sum(item["income"] for item in monthly), 2)
    valid_expense = round(sum(item["expense"] for item in monthly), 2)
    month_count = sum(1 for item in monthly if item["count"] > 0)
    avg_income = round(valid_income / month_count, 2) if month_count else 0

    personal_loan = sum(float(item.get("personal_loan_balance") or 0) for item in credit_summaries)
    enterprise_loan = sum(float(item.get("enterprise_loan_balance") or 0) for item in credit_summaries)
    loan_balance = round(personal_loan + enterprise_loan, 2)
    card_used = round(sum(float(item.get("card_used") or 0) for item in credit_summaries), 2)
    guarantee_balance = round(sum(float(item.get("personal_guarantee_balance") or 0) + float(item.get("enterprise_guarantee_balance") or 0) for item in credit_summaries), 2)
    overdue_total = round(sum(float(item.get("overdue_total") or 0) for item in credit_summaries), 2)
    high_risk_count = sum(item.get("risk") == "风险偏高" for item in credit_summaries)
    coverage_ratio = round(valid_income / loan_balance, 2) if loan_balance else None
    credit_count = len(credit_results)
    flow_file_count = len(flow_response.get("files") or [])
    financial_file_count = sum(1 for item in file_records if item.get("category") == "financial")
    financial_snapshot = extract_financial_snapshot(financial_result)
    flow_files = list(flow_response.get("files") or [])
    flow_transactions_by_file: dict[str, list[dict]] = defaultdict(list)
    for transaction in transactions:
        flow_transactions_by_file[source_filename(transaction.get("source") or "")].append(transaction)
    flow_quality_rows = []
    for file_item in flow_files:
        filename = normalize_text(file_item.get("filename"))
        quality = file_item.get("recognition_quality") or flow_recognition_quality(file_item, flow_transactions_by_file.get(filename, []))
        flow_quality_rows.append({"filename": filename, "source_mode": file_item.get("source_mode") or "", "quality": quality})
    credit_quality_rows = [
        {"filename": item.get("filename") or "", "name": credit.result_summary(item).get("name") or "", "quality": credit_recognition_quality(item)}
        for item in credit_results
    ]
    underwriting = build_underwriting_assessment(
        profile, credit_count, flow_file_count, financial_file_count, monthly, counterparties,
        valid_income, valid_expense, loan_balance, card_used, guarantee_balance, overdue_total,
        high_risk_count, flow_quality_rows, financial_snapshot,
    )
    incomplete = credit_count == 0 or flow_file_count == 0
    if high_risk_count or overdue_total > 0:
        risk = "需重点复核"
    elif incomplete:
        risk = "资料不完整"
    else:
        risk = "一般关注"

    warnings = []
    if high_risk_count:
        warnings.append(f"{high_risk_count} 份征信被识别为风险偏高，应优先复核逾期、担保和高使用率授信。")
    if overdue_total:
        warnings.append(f"企业征信识别逾期总额 {money(overdue_total)} 元。")
    if guarantee_balance:
        warnings.append(f"识别对外担保或表外余额 {money(guarantee_balance)} 元，建议核实实际代偿风险。")
    if flow_response.get("duplicate_transaction_count"):
        warnings.append(f"跨文件自动去除 {flow_response['duplicate_transaction_count']} 笔重复流水。")
    if incomplete:
        warnings.append("征信或流水资料缺失，当前综合判断仅供阶段性参考。")
    if financial_file_count == 0:
        warnings.append("未发现财务报表资料，暂不能完成报表收入、利润与流水回款的交叉验证。")
    elif financial_snapshot.get("recognized", 0) < 4:
        warnings.append("已发现财务资料，但核心财务科目识别不足，建议改传原始 Excel 或完整三表。")
    if flow_quality_rows:
        low_quality_count = sum(item["quality"].get("grade") == "低" for item in flow_quality_rows)
        if low_quality_count:
            warnings.append(f"{low_quality_count} 份流水识别质量偏低，已在报告中列出人工复核建议。")
    if not warnings:
        warnings.append("未触发高风险规则，仍应结合原始征信、流水用途及客户经营情况人工复核。")
    enterprise_status = enterprise_data.get("operating_status") or ""
    if enterprise_status and re.search(r"注销|吊销|撤销|清算|迁出", enterprise_status):
        warnings.insert(0, f"企查查工商状态识别为“{enterprise_status}”，应暂停授信判断并先核验主体存续情况。")
    dossier_sections = enterprise_dossier.get("sections") or {}
    for dossier_key in ("case_filings", "hearings"):
        dossier_section = dossier_sections.get(dossier_key) or {}
        record_count = len(dossier_section.get("records") or [])
        if record_count:
            warnings.append(f"企查查读取到 {record_count} 条{dossier_section.get('title') or '涉诉'}，应结合当事人身份、案由、金额及结案状态逐笔核验，不以记录数量直接判断风险。")

    classification_rows = [
        [item.get("relative_path") or item.get("name"), item.get("category_label"), item.get("reason"), item.get("status")]
        for item in file_records
    ]
    credit_template_rows = []
    credit_summary_iter = iter(credit_summaries)
    for item in [record for record in file_records if record.get("category") == "credit"]:
        summary = {}
        if item.get("status") == "分析完成":
            summary = next(credit_summary_iter, {}) or {}
        credit_template_rows.append([
            item.get("relative_path") or item.get("name"),
            summary.get("name") or "",
            summary.get("type") or "",
            summary.get("report_date") or "未识别",
            summary.get("risk") or "",
            item.get("status") or "",
        ])
    flow_file_map = {normalize_text(item.get("filename")): item for item in flow_response.get("files") or []}
    flow_template_rows = []
    for item in [record for record in file_records if record.get("category") == "flow"]:
        flow_file = flow_file_map.get(normalize_text(item.get("name"))) or {}
        accounts_text = "、".join(flow_file.get("accounts") or []) or "未识别"
        flow_template_rows.append([
            item.get("relative_path") or item.get("name"),
            accounts_text,
            flow_file.get("source_mode") or "",
            flow_file.get("transaction_count") or 0,
            flow_file.get("unique_transaction_count") if flow_file.get("unique_transaction_count") is not None else flow_file.get("transaction_count") or 0,
            item.get("status") or "",
        ])
    financial_template_rows = []
    for item in [record for record in file_records if record.get("category") == "financial"]:
        financial_template_rows.append([
            item.get("relative_path") or item.get("name"),
            item.get("status") or "",
            "已纳入财报识别与财务-流水一致性参考" if item.get("status") == "分析完成" else item.get("reason") or "",
        ])
    other_template_rows = [
        [item.get("relative_path") or item.get("name"), item.get("reason"), item.get("status")]
        for item in file_records
        if item.get("category") == "other"
    ]
    credit_rows = [[
        item.get("name"), item.get("type"), item.get("report_date") or "未识别", item.get("risk"),
        item.get("loan_count") or 0, item.get("personal_loan_balance") or 0, item.get("card_used") or 0,
        item.get("enterprise_loan_balance") or 0, item.get("personal_guarantee_balance") or 0,
        item.get("enterprise_guarantee_balance") or 0, item.get("overdue_total") or 0,
    ] for item in credit_summaries]
    account_rows = [[item["account"], item["file_count"], item["month_count"], item["count"], item["income"], item["expense"]] for item in accounts]
    monthly_rows = [[item["month"], item["count"], item["income"], item["expense"], round(item["income"] - item["expense"], 2)] for item in monthly]
    counterparty_rows = [[item["name"], item["count"], round(item["income"], 2), round(item["expense"], 2)] for item in counterparties]
    profile_rows = [
        ["主体类型", "企业" if profile["borrower_type"] == "enterprise" else "个人经营"],
        ["客户/企业", profile["subject_name"] or folder_name or "未填写"],
        ["所属行业", profile["industry"] or "未填写"],
        ["经营范围", profile["business_scope"] or "未填写"],
        ["实际经营情况", profile["business_description"] or "未填写"],
        ["拟申请金额", profile["target_loan_amount"] or "未填写"],
        ["拟申请期限（月）", profile["target_loan_term"] or "未填写"],
        ["已知月度还款", profile["existing_monthly_payment"] or "未填写"],
    ]
    enterprise_rows = [
        ["数据来源", enterprise_data["source"] or "未读取企查查 SVIP 企业数据"],
        ["查询时间", enterprise_data["queried_at"] or "—"],
        ["企业名称", enterprise_data["company_name"] or profile["subject_name"] or "未填写"],
        ["法定代表人", enterprise_data["legal_representative"] or "未识别"],
        ["统一社会信用代码", enterprise_data["credit_code"] or "未识别"],
        ["登记状态", enterprise_data["operating_status"] or "未识别"],
        ["注册资本", enterprise_data["registered_capital"] or "未识别"],
        ["成立日期", enterprise_data["established_date"] or "未识别"],
        ["企业类型", enterprise_data["company_type"] or "未识别"],
        ["所属行业", enterprise_data["industry"] or profile["industry"] or "未识别"],
        ["注册地址", enterprise_data["registered_address"] or "未识别"],
        ["经营范围", enterprise_data["business_scope"] or profile["business_scope"] or "未识别"],
    ]
    dossier_overview_rows = []
    dossier_export_blocks = []
    for dossier_key, definition in QCC_DOSSIER_QUERIES.items():
        section = dossier_sections.get(dossier_key) or {"title": definition["title"], "records": [], "summary": "", "error": "未读取"}
        record_count = len(section.get("records") or [])
        state = section.get("error") or section.get("summary") or (f"已读取 {record_count} 条记录" if record_count else "未返回相关记录")
        dossier_overview_rows.append([section.get("title") or definition["title"], record_count, state])
        dossier_export_blocks.append(table_block(f"企查查{section.get('title') or definition['title']}", ["项目", "内容"], qcc_dossier_rows(section)))
    underwriting_rows = [
        ["预审建议", underwriting["decision"]],
        ["有效经营月份", underwriting["active_months"]],
        ["月均收入", underwriting["avg_income"]],
        ["月均支出", underwriting["avg_expense"]],
        ["月均净流入", underwriting["avg_net"]],
        ["已识别债务（贷款+信用卡已用）", underwriting["identified_debt"]],
        ["担保/表外余额", underwriting["guarantee_balance"]],
        ["月度收入波动", f"{underwriting['income_cv']:.0%}" if underwriting["income_cv"] is not None else "资料不足"],
        ["第一大交易对象收入占比", f"{underwriting['top_share']:.0%}" if underwriting["top_share"] is not None else "资料不足"],
        ["拟融资简化月本金", underwriting["simplified_monthly_principal"] if underwriting["simplified_monthly_principal"] is not None else "未填写拟融资金额/期限"],
        ["保守可用于偿债现金流", underwriting["conservative_cash_for_debt"]],
        ["简化覆盖倍数", f"{underwriting['coverage']:.2f} 倍" if underwriting["coverage"] is not None else "未测算"],
        ["重要说明", "本项为本机保守压力测算，非银行核准额度或审批结论。"],
    ]
    financial_rows = [
        ["财务报表文件", financial_file_count],
        ["最新财务期间", financial_snapshot["period"]],
        ["财务分析关注程度", financial_snapshot["risk"]],
        ["已识别核心科目", financial_snapshot["recognized"]],
        ["有效比较期间", financial_snapshot["period_count"]],
        ["最新期间营业收入", financial_snapshot["revenue"] if financial_snapshot["revenue"] is not None else "资料不足"],
        ["最新期间净利润", financial_snapshot["net_profit"] if financial_snapshot["net_profit"] is not None else "资料不足"],
        ["流水年化收入（按月均×12）", round(underwriting["avg_income"] * 12, 2) if underwriting["active_months"] else "资料不足"],
        ["口径提示", "财报期间、含税口径、收付实现与流水口径可能不同，差异必须结合原件、税票和合同核验。"],
    ]
    recognition_rows = []
    for item in credit_quality_rows:
        quality = item["quality"]
        recognition_rows.append([item["filename"] or item["name"], "征信", quality["grade"], quality["score"], "是" if quality["review_required"] else "否", quality["reason"]])
    for item in flow_quality_rows:
        quality = item["quality"]
        recognition_rows.append([item["filename"], "流水", quality["grade"], quality["score"], "是" if quality["review_required"] else "否", f"建议抽查 {quality.get('sample_count', 0)} 笔；{quality['reason']}"])

    blocks = [
        table_block("客户尽调设定", ["项目", "内容"], profile_rows),
        table_block("企查查企业工商信息", ["项目", "内容"], enterprise_rows),
        table_block("企查查企业尽调扩展信息", ["资料类型", "返回记录", "摘要/状态"], dossier_overview_rows),
        *dossier_export_blocks,
        table_block("综合结论", ["项目", "数值"], [
            ["客户文件夹", folder_name or "未命名文件夹"],
            ["综合判断", risk],
            ["预审建议", underwriting["decision"]],
            ["征信文件", credit_count],
            ["流水文件", flow_file_count],
            ["财务文件", financial_file_count],
            ["流水唯一交易", len(transactions)],
            ["跨文件重复交易", flow_response.get("duplicate_transaction_count") or 0],
            ["贷款余额", loan_balance],
            ["信用卡已用", card_used],
            ["担保/表外余额", guarantee_balance],
            ["有效收入流水", valid_income],
            ["月均有效收入", avg_income],
            ["收入流水/贷款余额（参考）", coverage_ratio if coverage_ratio is not None else "不适用"],
        ]),
        table_block("授信尽调与融资承载力测算", ["项目", "结果"], underwriting_rows),
        table_block("资料缺口与补充建议", ["序号", "建议"], [[idx, text] for idx, text in enumerate(underwriting["materials"], start=1)]),
        table_block("财务报表与流水交叉参考", ["项目", "结果"], financial_rows),
        table_block("识别质量与人工复核", ["文件", "类型", "质量", "完整度评分", "建议复核", "复核依据"], recognition_rows),
        table_block("征信资料模板", ["文件", "客户/企业", "类型", "报告日期", "风险", "状态"], credit_template_rows),
        table_block("流水资料模板", ["文件", "识别账户", "读取方式", "识别笔数", "去重后笔数", "状态"], flow_template_rows),
        table_block("财务资料模板", ["文件", "状态", "说明"], financial_template_rows),
        table_block("其他/跳过文件", ["文件", "判断依据", "状态"], other_template_rows),
        table_block("文件自动分类", ["文件", "分类", "判断依据", "状态"], classification_rows),
        table_block("征信汇总", ["客户/企业", "类型", "报告日期", "风险", "未结清笔数", "个人贷款余额", "信用卡已用", "企业借贷余额", "个人担保", "企业表外/担保", "逾期总额"], credit_rows),
        table_block("流水账户汇总", ["账户", "文件数", "月份数", "交易笔数", "有效收入", "有效支出"], account_rows),
        table_block("流水月度汇总", ["月份", "有效笔数", "有效收入", "有效支出", "净流水"], monthly_rows),
        table_block("主要收入交易对象", ["交易对象", "笔数", "收入", "支出"], counterparty_rows),
        table_block("风险提示与复核建议", ["序号", "提示"], [[idx, text] for idx, text in enumerate(warnings, start=1)]),
        table_block("处理异常", ["文件", "问题"], [[item.get("file"), item.get("error")] for item in errors]),
    ]
    for idx, item in enumerate(credit_results, start=1):
        name = credit.result_summary(item).get("name") or f"第{idx}份征信"
        for block in credit.result_export_blocks(item):
            blocks.append({**block, "title": f"征信明细 - {name} - {block['title']}"})

    def td(value):
        return html.escape(str(value if value is not None else ""))

    credit_html = "".join(
        f"<tr><td>{td(row[0])}</td><td>{td(row[1])}</td><td>{td(row[2])}</td><td>{td(row[3])}</td><td>{row[4]}</td><td>{money(row[5])}</td><td>{money(row[6])}</td><td>{money(row[7])}</td><td>{money(row[8] + row[9])}</td><td>{money(row[10])}</td></tr>"
        for row in credit_rows
    ) or '<tr><td colspan="10">未识别到征信文件</td></tr>'
    account_html = "".join(
        f"<tr><td>{td(row[0])}</td><td>{row[1]}</td><td>{row[2]}</td><td>{row[3]}</td><td>{money(row[4])}</td><td>{money(row[5])}</td></tr>"
        for row in account_rows
    ) or '<tr><td colspan="6">未识别到流水账户</td></tr>'
    month_html = "".join(
        f"<tr><td>{td(row[0])}</td><td>{row[1]}</td><td>{money(row[2])}</td><td>{money(row[3])}</td><td>{money(row[4])}</td></tr>"
        for row in monthly_rows
    ) or '<tr><td colspan="5">暂无月度流水</td></tr>'
    file_html = "".join(
        f"<tr><td>{td(row[0])}</td><td>{td(row[1])}</td><td>{td(row[2])}</td><td>{td(row[3])}</td></tr>"
        for row in classification_rows
    )
    credit_template_html = "".join(
        f"<tr><td>{td(row[0])}</td><td>{td(row[1])}</td><td>{td(row[2])}</td><td>{td(row[3])}</td><td>{td(row[4])}</td><td>{td(row[5])}</td></tr>"
        for row in credit_template_rows
    ) or '<tr><td colspan="6">未识别到征信资料</td></tr>'
    flow_template_html = "".join(
        f"<tr><td>{td(row[0])}</td><td>{td(row[1])}</td><td>{td(row[2])}</td><td>{row[3]}</td><td>{row[4]}</td><td>{td(row[5])}</td></tr>"
        for row in flow_template_rows
    ) or '<tr><td colspan="6">未识别到流水资料</td></tr>'
    financial_template_html = "".join(
        f"<tr><td>{td(row[0])}</td><td>{td(row[1])}</td><td>{td(row[2])}</td></tr>"
        for row in financial_template_rows
    ) or '<tr><td colspan="3">未识别到财务资料</td></tr>'
    other_template_html = "".join(
        f"<tr><td>{td(row[0])}</td><td>{td(row[1])}</td><td>{td(row[2])}</td></tr>"
        for row in other_template_rows
    ) or '<tr><td colspan="3">暂无其他/跳过文件</td></tr>'
    warning_html = "".join(f"<li>{td(item)}</li>" for item in warnings)
    assessment_html = "".join(f"<li>{td(item)}</li>" for item in underwriting["findings"])
    material_html = "".join(f"<li>{td(item)}</li>" for item in underwriting["materials"])
    quality_html = "".join(
        f"<tr><td>{td(row[0])}</td><td>{td(row[1])}</td><td><span class='pill'>{td(row[2])}</span></td><td>{td(row[3])}</td><td>{td(row[4])}</td><td>{td(row[5])}</td></tr>"
        for row in recognition_rows
    ) or '<tr><td colspan="6">未形成可评估的识别质量记录</td></tr>'
    detail_html = "".join(
        f'<section class="credit-detail"><h3>征信明细：{td(credit.result_summary(item).get("name") or f"第{idx}份")}</h3>{item.get("report_html") or ""}</section>'
        for idx, item in enumerate(credit_results, start=1)
    )
    dossier_overview_html = "".join(
        f"<tr><td>{td(row[0])}</td><td>{td(row[1])}</td><td>{td(row[2])}</td></tr>" for row in dossier_overview_rows
    ) or '<tr><td colspan="3">暂未读取企业尽调扩展资料</td></tr>'
    dossier_detail_html = "".join(
        f"<section class='class-card'><h4>{td((dossier_sections.get(key) or {}).get('title') or definition['title'])}</h4>"
        f"<div class='table-wrap'><table><thead><tr><th>项目</th><th>内容</th></tr></thead><tbody>"
        + "".join(f"<tr><th>{td(row[0])}</th><td>{td(row[1])}</td></tr>" for row in qcc_dossier_rows(dossier_sections.get(key) or {}))
        + "</tbody></table></div></section>"
        for key, definition in QCC_DOSSIER_QUERIES.items()
    )
    report_html = f"""
    <article class="report-body">
      <div class="report-title"><div><h2>{td(folder_name or '客户')}综合分析报告</h2><p>生成时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}；综合判断：<strong>{td(risk)}</strong></p></div><span class="pill">{td(risk)}</span></div>
      <h3>一、客户尽调设定</h3>
      <table><tbody>{''.join(f'<tr><th>{td(row[0])}</th><td>{td(row[1])}</td></tr>' for row in profile_rows)}</tbody></table>
      <h3>二、企查查企业工商信息</h3>
      <table><tbody>{''.join(f'<tr><th>{td(row[0])}</th><td>{td(row[1])}</td></tr>' for row in enterprise_rows)}</tbody></table>
      <p class="note">企查查工商信息仅作客户身份及经营背景核验，须以营业执照、最新登记信息及原始资料为准。</p>
      <h3>三、企查查企业尽调扩展信息</h3>
      <table><thead><tr><th>资料类型</th><th>返回记录</th><th>摘要/状态</th></tr></thead><tbody>{dossier_overview_html}</tbody></table>
      <div class="class-grid">{dossier_detail_html}</div>
      <p class="note">工商变更、立案、开庭及专利数据仅作尽调线索；涉诉必须核验当事人身份、案由、标的、进度和结案情况。</p>
      <h3>四、综合指标</h3>
      <table><thead><tr><th>贷款余额</th><th>信用卡已用</th><th>担保/表外余额</th><th>有效收入流水</th><th>月均有效收入</th><th>流水月份</th></tr></thead><tbody><tr><td>{money(loan_balance)}</td><td>{money(card_used)}</td><td>{money(guarantee_balance)}</td><td>{money(valid_income)}</td><td>{money(avg_income)}</td><td>{month_count}</td></tr></tbody></table>
      <h3>五、授信尽调意见：{td(underwriting['decision'])}</h3>
      <table><thead><tr><th>有效经营月份</th><th>月均收入</th><th>月均净流入</th><th>已识别债务</th><th>拟融资简化月本金</th><th>保守覆盖</th></tr></thead><tbody><tr><td>{underwriting['active_months']}</td><td>{money(underwriting['avg_income'])}</td><td>{money(underwriting['avg_net'])}</td><td>{money(underwriting['identified_debt'])}</td><td>{money(underwriting['simplified_monthly_principal']) if underwriting['simplified_monthly_principal'] is not None else '未测算'}</td><td>{f"{underwriting['coverage']:.2f} 倍" if underwriting['coverage'] is not None else '未测算'}</td></tr></tbody></table>
      <ul>{assessment_html}</ul>
      <h3>六、资料缺口与补充建议</h3><ul>{material_html}</ul>
      <h3>七、财务报表与流水交叉参考</h3>
      <table><tbody>{''.join(f'<tr><th>{td(row[0])}</th><td>{td(row[1]) if not isinstance(row[1], (int, float, Decimal)) else money(row[1])}</td></tr>' for row in financial_rows)}</tbody></table>
      <h3>八、识别质量与人工复核</h3><div class="table-wrap"><table><thead><tr><th>文件</th><th>类型</th><th>质量</th><th>完整度评分</th><th>建议复核</th><th>复核依据</th></tr></thead><tbody>{quality_html}</tbody></table></div>
      <h3>九、风险提示与复核建议</h3><ul>{warning_html}</ul>
      <h3>十、资料分类模板</h3>
      <div class="class-grid">
        <section class="class-card"><h4>征信资料模板</h4><p class="note">用于查看个人/企业征信文件是否识别成功，以及报告主体、日期和风险等级。</p><div class="table-wrap"><table><thead><tr><th>文件</th><th>客户/企业</th><th>类型</th><th>报告日期</th><th>风险</th><th>状态</th></tr></thead><tbody>{credit_template_html}</tbody></table></div></section>
        <section class="class-card"><h4>流水资料模板</h4><p class="note">用于查看银行流水、微信/支付宝明细、Excel 流水等是否进入流水统计。</p><div class="table-wrap"><table><thead><tr><th>文件</th><th>识别账户</th><th>读取方式</th><th>识别笔数</th><th>去重后笔数</th><th>状态</th></tr></thead><tbody>{flow_template_html}</tbody></table></div></section>
      </div>
      <section class="class-card"><h4>财务资料模板</h4><p class="note">财务报表会用于经营指标分析，并与流水回款进行口径交叉参考。</p><div class="table-wrap"><table><thead><tr><th>文件</th><th>状态</th><th>说明</th></tr></thead><tbody>{financial_template_html}</tbody></table></div></section>
      <details class="other-files"><summary>其他/跳过文件</summary><table><thead><tr><th>文件</th><th>判断依据</th><th>状态</th></tr></thead><tbody>{other_template_html}</tbody></table></details>
      <h3>十一、文件自动分类明细</h3><table><thead><tr><th>文件</th><th>分类</th><th>判断依据</th><th>状态</th></tr></thead><tbody>{file_html}</tbody></table>
      <h3>十二、征信汇总</h3><table><thead><tr><th>客户/企业</th><th>类型</th><th>报告日期</th><th>风险</th><th>未结清笔数</th><th>个人贷款</th><th>信用卡已用</th><th>企业借贷</th><th>担保/表外</th><th>逾期总额</th></tr></thead><tbody>{credit_html}</tbody></table>
      <h3>十三、流水账户汇总</h3><table><thead><tr><th>账户</th><th>文件数</th><th>月份数</th><th>有效笔数</th><th>有效收入</th><th>有效支出</th></tr></thead><tbody>{account_html}</tbody></table>
      <h3>十四、流水月度汇总</h3><table><thead><tr><th>月份</th><th>有效笔数</th><th>有效收入</th><th>有效支出</th><th>净流水</th></tr></thead><tbody>{month_html}</tbody></table>
      <p class="note">本报告由本机自动识别生成。识别质量评分只反映已提取字段完整度，不能替代原件核验；综合意见及压力测算不等同于银行最终审批结论。</p>
      {detail_html}
    </article>
    """
    return {
        "folder_name": folder_name,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "risk": risk,
        "report_html": report_html,
        "export_blocks": blocks,
        "metrics": {
            "loan_balance": loan_balance,
            "card_used": card_used,
            "guarantee_balance": guarantee_balance,
            "valid_income": valid_income,
            "valid_expense": valid_expense,
            "avg_income": avg_income,
            "month_count": month_count,
            "credit_count": credit_count,
        "flow_file_count": flow_file_count,
            "financial_file_count": financial_file_count,
            "transaction_count": len(transactions),
            "duplicate_count": flow_response.get("duplicate_transaction_count") or 0,
        },
        "files": file_records,
        "errors": errors,
        "underwriting": underwriting,
        "profile": profile,
        "recognition_quality": {"credits": credit_quality_rows, "flows": flow_quality_rows},
    }


def run_comprehensive_job(job_id: str, manifest: list[dict], folder_name: str, passwords: list[str], profile: dict | None = None) -> None:
    try:
        credit_results = []
        flow_results = []
        flow_transactions = []
        financial_files = []
        financial_errors = []
        errors = []
        total = len(manifest) or 1
        for idx, item in enumerate(manifest, start=1):
            path = Path(item["path"])
            category, reason = classify_file(path, item["name"])
            item["category"] = category
            item["category_label"] = {"credit": "征信", "flow": "流水", "financial": "财务报表", "other": "其他/跳过"}[category]
            item["reason"] = reason
            if category == "other":
                item["status"] = "已跳过"
                continue

            def progress(file_pct, message, idx=idx, item=item):
                overall = min(99, int(((idx - 1) + file_pct / 100) * 100 / total))
                set_job(job_id, status="running", percent=overall, message=f"第 {idx}/{total} 个文件：{item['name']} - {message}")

            try:
                if category == "credit":
                    analysis_path = prepare_credit_pdf(path, passwords, path.parent)
                    result = credit.analyze_file(analysis_path, progress=progress)
                    result["filename"] = item["name"]
                    credit_results.append(result)
                elif category == "flow":
                    result = flow.analyze_file(path, progress=progress, passwords=passwords)
                    rewrite_flow_sources(result, path.name, item["name"])
                    flow_results.append({key: value for key, value in result.items() if key != "transactions"})
                    flow_transactions.extend(result.get("transactions") or [])
                else:
                    result = financial.analyze_file(path, passwords)
                    result["filename"] = item["name"]
                    financial_files.append(result)
                item["status"] = "分析完成"
            except Exception as exc:
                item["status"] = "分析失败"
                errors.append({"file": item["relative_path"], "error": str(exc)})
                if category == "financial":
                    financial_errors.append({"file": item["name"], "error": str(exc)})

        flow_response = flow.build_flow_response(flow_results, flow_transactions)
        normalized_profile = normalize_underwriting_profile(profile)
        financial_result = financial.build_result(
            normalized_profile.get("subject_name") or folder_name,
            normalized_profile.get("business_scope") or normalized_profile.get("industry"),
            normalized_profile.get("business_description"),
            "auto",
            financial_files,
            financial_errors,
        ) if financial_files or financial_errors else None
        result = build_comprehensive_result(
            folder_name, manifest, credit_results, flow_response, errors,
            profile=normalized_profile, financial_result=financial_result,
        )
        set_job(job_id, status="done", percent=100, message="综合分析完成", result=result)
    except Exception as exc:
        set_job(job_id, status="error", percent=100, message=str(exc), error=str(exc), trace=traceback.format_exc())


def build_docx(result: dict) -> bytes:
    from docx import Document
    from docx.enum.table import WD_TABLE_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Inches, Pt

    doc = Document()
    section = doc.sections[0]
    section.left_margin = Inches(0.55)
    section.right_margin = Inches(0.55)
    section.top_margin = Inches(0.6)
    section.bottom_margin = Inches(0.6)
    style = doc.styles["Normal"]
    style.font.name = "Microsoft YaHei"
    style.font.size = Pt(9)
    title = doc.add_paragraph()
    title.alignment = WD_ALIGN_PARAGRAPH.CENTER
    run = title.add_run(f"{result.get('folder_name') or '客户'}综合分析报告")
    run.bold = True
    run.font.size = Pt(18)
    for block in result.get("export_blocks") or []:
        heading = doc.add_paragraph()
        heading.add_run(block["title"]).bold = True
        table = doc.add_table(rows=1, cols=len(block["headers"]))
        table.style = "Table Grid"
        table.alignment = WD_TABLE_ALIGNMENT.CENTER
        for cell, header in zip(table.rows[0].cells, block["headers"]):
            cell.text = str(header)
            cell.paragraphs[0].runs[0].bold = True
        for row in block["rows"]:
            cells = table.add_row().cells
            for cell, value in zip(cells, row):
                cell.text = money(value) if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool) else str(value or "")
    bio = BytesIO()
    doc.save(bio)
    return bio.getvalue()


def build_xlsx(result: dict) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = Workbook()
    wb.remove(wb.active)
    used = set()
    for block in result.get("export_blocks") or []:
        base = re.sub(r"[\[\]:*?/\\]", "", block["title"])[:28] or "报告"
        name = base
        idx = 1
        while name in used:
            name = f"{base[:27]}{idx}"
            idx += 1
        used.add(name)
        ws = wb.create_sheet(name)
        ws.append(block["headers"])
        for row in block["rows"]:
            ws.append(row)
        ws.freeze_panes = "A2"
        for cell in ws[1]:
            cell.font = Font(bold=True, color="1F334A")
            cell.fill = PatternFill("solid", fgColor="EAF1F8")
            cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        for row in ws.iter_rows(min_row=2):
            for cell in row:
                cell.alignment = Alignment(vertical="top", wrap_text=True)
                if isinstance(cell.value, (int, float)):
                    cell.number_format = "#,##0.00"
        for col in range(1, ws.max_column + 1):
            letter = get_column_letter(col)
            width = max(len(str(ws.cell(row=row, column=col).value or "")) for row in range(1, min(ws.max_row, 100) + 1)) + 3
            ws.column_dimensions[letter].width = min(max(width, 12), 36)
    bio = BytesIO()
    wb.save(bio)
    return bio.getvalue()


def build_pdf(result: dict) -> bytes:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    font_name = "Helvetica"
    for font_path in [
        "/System/Library/Fonts/STHeiti Light.ttc",
        "/System/Library/Fonts/Hiragino Sans GB.ttc",
        "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
    ]:
        try:
            pdfmetrics.registerFont(TTFont("ComprehensiveCN", font_path))
            font_name = "ComprehensiveCN"
            break
        except Exception:
            continue
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle("TitleCN", parent=styles["Title"], fontName=font_name, fontSize=18, leading=24, alignment=1)
    heading_style = ParagraphStyle("HeadingCN", parent=styles["Heading2"], fontName=font_name, fontSize=12, leading=16, spaceBefore=8, spaceAfter=4)
    cell_style = ParagraphStyle("CellCN", parent=styles["BodyText"], fontName=font_name, fontSize=6.5, leading=8)
    bio = BytesIO()
    page = landscape(A4)
    doc = SimpleDocTemplate(bio, pagesize=page, leftMargin=9 * mm, rightMargin=9 * mm, topMargin=9 * mm, bottomMargin=9 * mm)
    story = [Paragraph(html.escape(f"{result.get('folder_name') or '客户'}综合分析报告"), title_style), Spacer(1, 4 * mm)]
    usable = page[0] - 18 * mm
    for block in result.get("export_blocks") or []:
        story.append(Paragraph(html.escape(block["title"]), heading_style))
        rows = [[Paragraph(html.escape(str(value)), cell_style) for value in block["headers"]]]
        for row in block["rows"]:
            rows.append([Paragraph(html.escape(money(value) if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool) else str(value or "")), cell_style) for value in row])
        widths = [usable / max(1, len(block["headers"]))] * len(block["headers"])
        table = Table(rows, colWidths=widths, repeatRows=1)
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#EAF1F8")),
            ("FONTNAME", (0, 0), (-1, -1), font_name),
            ("GRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#CBD5E1")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 2.5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 2.5),
            ("TOPPADDING", (0, 0), (-1, -1), 2.5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
        ]))
        story.extend([table, Spacer(1, 3 * mm)])
    doc.build(story)
    return bio.getvalue()


def build_export(result: dict, fmt: str) -> tuple[bytes, str, str]:
    title = safe_filename(f"{result.get('folder_name') or '客户'}综合分析报告")
    fmt = normalize_text(fmt).lower()
    if fmt == "pdf":
        return build_pdf(result), f"{title}.pdf", "application/pdf"
    if fmt in {"word", "docx"}:
        return build_docx(result), f"{title}.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    if fmt in {"excel", "xlsx"}:
        return build_xlsx(result), f"{title}.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    raise ValueError("不支持的下载格式。")


INDEX = r"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>征信与流水综合分析</title><style>
:root{--ink:#edf7ff;--muted:#a9bad2;--line:rgba(255,255,255,.16);--panel:rgba(255,255,255,.10);--nav:transparent;--blue:#70e7ff;--green:#58efb3;--red:#ff6b8a;--shadow:0 24px 70px rgba(0,0,0,.20)}*{box-sizing:border-box}body{margin:0;min-height:100vh;background:radial-gradient(circle at 18% 10%,rgba(112,231,255,.34),transparent 30%),radial-gradient(circle at 82% 16%,rgba(189,124,255,.30),transparent 32%),linear-gradient(135deg,#0b1328,#15244a 58%,#080d1c);color:var(--ink);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","Microsoft YaHei",sans-serif;line-height:1.5}body:before{content:"";position:fixed;inset:0;pointer-events:none;background:linear-gradient(rgba(255,255,255,.035) 1px,transparent 1px),linear-gradient(90deg,rgba(255,255,255,.028) 1px,transparent 1px);background-size:42px 42px;mask-image:radial-gradient(circle at 50% 20%,#000,transparent 75%)}.shell{position:relative;display:grid;grid-template-columns:360px minmax(0,1fr);min-height:100vh}.side{background:linear-gradient(180deg,rgba(255,255,255,.13),rgba(255,255,255,.055));border-right:1px solid rgba(255,255,255,.18);box-shadow:24px 0 70px rgba(0,0,0,.18);backdrop-filter:blur(22px);color:#fff;padding:22px}.main{padding:22px;min-width:0;background:transparent}.brand h1{font-size:22px;margin:0 0 6px;letter-spacing:.03em}.brand p{font-size:13px;color:#bcd0e8;margin:0 0 16px}.box{border:1px solid rgba(255,255,255,.18);background:linear-gradient(145deg,rgba(255,255,255,.12),rgba(255,255,255,.055));border-radius:20px;padding:14px;margin-bottom:14px;box-shadow:0 24px 70px rgba(0,0,0,.20);backdrop-filter:blur(20px)}.template-mini h3{font-size:15px;margin:0 0 10px}.template-mini ul{margin:8px 0 0 18px;padding:0;color:#dce6f1;font-size:13px}.template-mini li{margin:5px 0}.drop{border:1px dashed rgba(112,231,255,.36);border-radius:18px;padding:18px;text-align:center;color:#dce6f1;background:rgba(255,255,255,.055)}.drop strong{display:block;color:#fff}.native-file,textarea,input,select{width:100%;margin-top:10px}textarea,input,select{border:1px solid rgba(255,255,255,.18);background:rgba(8,15,34,.46);color:#edf7ff;border-radius:14px;padding:9px}textarea{min-height:72px}select option{background:#101a34}.underwriting{margin-top:12px;padding:11px;border:1px solid rgba(112,231,255,.22);background:rgba(112,231,255,.05);border-radius:14px}.underwriting summary{cursor:pointer;font-weight:700;color:#dff9ff}.underwriting label{display:block;margin-top:9px;color:#cfe2f3;font-size:12px}.file-name,.status{font-size:13px;color:#dce6f1;margin-top:10px;white-space:pre-wrap;word-break:break-all}.btn-row{display:flex;gap:8px;margin-top:12px;flex-wrap:wrap}button{border:1px solid rgba(255,255,255,.14);border-radius:13px;padding:10px 14px;cursor:pointer;background:rgba(255,255,255,.13);color:#edf7ff}button.primary{background:linear-gradient(135deg,#70e7ff,#7a8cff);color:#06111f;box-shadow:0 12px 30px rgba(112,231,255,.25);font-weight:700}button.ghost{background:rgba(255,255,255,.06);border-color:rgba(255,255,255,.20);color:#dcecff}button:disabled{opacity:.55}.progress{height:10px;background:rgba(255,255,255,.13);border-radius:999px;overflow:hidden;margin-top:10px}.progress span{display:block;height:100%;width:0;background:linear-gradient(90deg,#70e7ff,#bd7cff)}.metrics{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:12px;margin-bottom:16px}.metric,.panel,.class-card,.other-files{background:linear-gradient(145deg,rgba(255,255,255,.12),rgba(255,255,255,.055));border:1px solid rgba(255,255,255,.18);border-radius:20px;box-shadow:0 24px 70px rgba(0,0,0,.20);backdrop-filter:blur(20px)}.metric{padding:14px}.metric span{display:block;color:#a9bad2;font-size:13px}.metric strong{display:block;font-size:24px;margin-top:8px;color:#f1fbff;text-shadow:0 0 22px rgba(112,231,255,.25)}.metric small{color:#a9bad2}.panel{padding:16px;margin-bottom:16px;overflow:hidden}.toolbar{display:flex;justify-content:space-between;gap:12px;align-items:center;margin-bottom:12px}.toolbar h2{font-size:18px;margin:0;color:#f3f9ff}.actions{display:flex;gap:8px;flex-wrap:wrap}.actions button{background:rgba(255,255,255,.10);color:#cff6ff;border:1px solid rgba(112,231,255,.18)}.empty{color:#a9bad2;background:rgba(255,255,255,.055);border:1px dashed rgba(255,255,255,.16);padding:28px;text-align:center;border-radius:18px}table{border-collapse:collapse;width:100%;min-width:820px;margin:10px 0 18px;color:#eaf4ff}th,td{border:1px solid rgba(255,255,255,.13);padding:8px;text-align:left;font-size:14px;vertical-align:top}th{background:rgba(255,255,255,.10);color:#cde1f6}.table-wrap{overflow:auto}.report-body h2{font-size:22px;margin:0;color:#f3f9ff}.report-body h3{font-size:16px;margin:22px 0 8px;color:#f3f9ff}.report-body h4{font-size:15px;margin:0 0 4px;color:#f3f9ff}.report-title{display:flex;justify-content:space-between;gap:12px}.pill{display:inline-flex;height:fit-content;border-radius:999px;padding:4px 10px;background:rgba(112,231,255,.12);color:#bdf6ff;border:1px solid rgba(112,231,255,.22)}.note{font-size:13px;color:#a9bad2}.class-grid{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin:10px 0 12px}.class-card{padding:12px;overflow:hidden}.class-card table{min-width:680px;margin-bottom:4px}.other-files{border-style:dashed;padding:10px 12px;margin-bottom:14px}.other-files summary{cursor:pointer;color:#d9efff;font-weight:600}.credit-detail{border-top:2px solid rgba(255,255,255,.16);margin-top:28px;padding-top:16px}.credit-detail .report-title{display:none}.debug{white-space:pre-wrap;font-size:12px;color:#a9bad2;max-height:140px;overflow:auto}@media(max-width:980px){.shell{grid-template-columns:1fr}.metrics{grid-template-columns:1fr 1fr}.class-grid{grid-template-columns:1fr}}@media(max-width:620px){.metrics{grid-template-columns:1fr}.main,.side{padding:14px}}@media print{body{background:#fff;color:#172033}.side,.actions,.debug{display:none}.shell{display:block}.main{padding:0}.panel,.metric,.class-card{box-shadow:none;background:#fff;color:#172033;border:0}table{color:#172033}th,td{border-color:#cfd7e3}th{background:#f3f6f9;color:#405065}}
</style></head><body><div class="shell"><aside class="side"><div class="brand"><h1>客户综合分析</h1><p>选择一个同时包含征信和流水的客户文件夹，系统将在本机自动分类、分析并生成综合报告。</p></div>
<section class="box"><form id="form">
  <div class="drop" id="drop"><strong>选择客户文件夹</strong><small>支持征信、流水及财务报表 PDF/Excel/图片</small></div>
  <input id="folder" class="native-file" type="file" webkitdirectory directory multiple required>
  <div id="fileName" class="file-name">尚未选择文件夹</div>
  <label><small>文件密码（如有，每行一个）</small><textarea id="passwords" placeholder="可填写 PDF 或流水文件密码"></textarea></label>
  <details class="underwriting" open><summary>尽调设定（建议填写，结果更贴近实际经营）</summary>
    <label>主体类型<select id="borrowerType"><option value="enterprise">企业</option><option value="personal">个人经营</option></select></label>
    <label>客户/企业名称<input id="subjectName" placeholder="如：XX科技有限公司 / 张三"></label>
    <label>所属行业<input id="industry" placeholder="如：门窗制造、贸易、餐饮、工程"></label>
    <label>营业执照经营范围<textarea id="businessScope" placeholder="粘贴经营范围，可用于行业判断"></textarea></label>
    <label>实际经营描述<textarea id="businessDescription" placeholder="主营产品、上下游、结算方式、账期、淡旺季、资金用途等"></textarea></label>
    <label>拟申请金额（元）<input id="targetLoanAmount" type="number" min="0" step="1000" placeholder="可不填"></label>
    <label>拟申请期限（月）<input id="targetLoanTerm" type="number" min="1" max="360" value="12"></label>
    <label>已知月度还款（元）<input id="existingMonthlyPayment" type="number" min="0" step="100" placeholder="不含本次拟融资，可不填"></label>
  </details>
  <details class="underwriting" open><summary>企查查 SVIP 企业工商信息</summary>
    <p class="note">已接入本机企查查 SVIP/MCP 企业数据授权。填写企业名称后点击读取，将自动带入基本工商、工商变更、立案信息、开庭公告与专利情况；不会读取浏览器登录信息，也不会将密钥写入报告或 GitHub。</p>
    <div class="btn-row"><button id="qccLookup" type="button">读取企业工商信息</button><button id="qccOpen" class="ghost" type="button">打开已登录企查查</button></div>
    <div id="qccStatus" class="file-name">正在检查本机企查查授权…</div>
  </details>
  <div class="btn-row"><button id="submitBtn" class="primary">自动分类并综合分析</button><button id="resetBtn" class="ghost" type="button">清空</button></div>
</form><div class="progress"><span id="progressBar"></span></div><div id="status" class="status">请选择客户文件夹。</div></section>
<section class="box template-mini"><h3>分类查看模板</h3><ul><li><strong>征信资料：</strong>文件名含“征信、信用报告、人行报告”等，或 PDF 首页内容明确为征信，会进入征信汇总。</li><li><strong>流水资料：</strong>PDF/Excel/图片流水、交易明细、历史明细、微信/支付宝明细，会进入流水统计。</li><li><strong>财务资料：</strong>资产负债表、利润表、现金流量表、科目余额表等会进入财务分析，并与流水交叉参考。</li><li><strong>其他资料：</strong>营业执照、合同、申请表等默认跳过，不影响本次综合分析。</li></ul></section><p class="note" style="color:#c7d1df">识别质量低或经 OCR 读取的文件会列出抽查建议；综合意见只用于贷前筛查和人工复核，不代表银行最终审批。</p></aside>
<main class="main"><section class="metrics"><div class="metric"><span>预审建议</span><strong id="mRisk">-</strong><small>需结合原件人工复核</small></div><div class="metric"><span>贷款余额</span><strong id="mLoan">-</strong><small>征信口径</small></div><div class="metric"><span>有效收入流水</span><strong id="mIncome">-</strong><small>自动剔除常见非经营项</small></div><div class="metric"><span>月均有效收入</span><strong id="mAvg">-</strong><small>按有效月份</small></div></section>
<section class="panel"><div class="toolbar"><h2>综合报告</h2><div class="actions"><button id="pdfBtn" disabled>下载PDF</button><button id="wordBtn" disabled>下载Word</button><button id="excelBtn" disabled>下载Excel</button><button id="printBtn">打印</button></div></div><div id="result"><div class="empty">选择客户文件夹后，这里会显示征信、流水与综合风险提示。</div></div></section><section class="panel"><h2>处理诊断</h2><div id="debug" class="debug">等待分析。</div></section></main></div>
<script>
const folder=document.getElementById('folder'),fileName=document.getElementById('fileName'),statusEl=document.getElementById('status'),progressBar=document.getElementById('progressBar'),result=document.getElementById('result'),debug=document.getElementById('debug'),submitBtn=document.getElementById('submitBtn'),qccStatus=document.getElementById('qccStatus'),qccLookupBtn=document.getElementById('qccLookup');let currentJobId=null,lastData=null,enterpriseData=null,enterpriseDossier=null;
const money=v=>Number(v||0).toLocaleString('zh-CN',{minimumFractionDigits:2,maximumFractionDigits:2});
function rootName(){const f=folder.files[0];return f&&f.webkitRelativePath?f.webkitRelativePath.split('/')[0]:'客户文件夹'}
function updateFiles(){const files=[...folder.files];fileName.textContent=files.length?`${rootName()}：${files.length} 个文件`:'尚未选择文件夹'}
function setProgress(v){progressBar.style.width=`${Math.max(0,Math.min(100,Number(v)||0))}%`}
function setDownloads(on){['pdfBtn','wordBtn','excelBtn'].forEach(id=>document.getElementById(id).disabled=!on)}
folder.addEventListener('change',updateFiles);
function qccSummary(data,dossier){const s=(dossier&&dossier.sections)||{};const count=k=>((s[k]||{}).records||[]).length;return `已读取：${data.company_name||'企业'}｜状态：${data.operating_status||'未识别'}｜变更 ${count('changes')} 条｜立案 ${count('case_filings')} 条｜开庭 ${count('hearings')} 条｜专利 ${count('patents')} 条。使用本机 SVIP/MCP 授权，不会写入报告或同步密钥。`}
async function loadQccStatus(){const panel=qccStatus.closest('details');if(panel){const note=panel.querySelector('.note');if(note)note.textContent='已接入本机企查查 SVIP/MCP 企业数据授权。填写企业名称后点击读取，将自动带入基本工商、工商变更、立案信息、开庭公告与专利情况；不会读取浏览器登录信息，也不会将密钥写入报告或 GitHub。'}try{const res=await fetch('/qcc/status');const data=await res.json();if(!res.ok||!data.authorized)throw new Error(data.message||'未检测到本机企查查授权');qccStatus.textContent=data.message;qccLookupBtn.disabled=false}catch(err){qccStatus.textContent=err.message;qccLookupBtn.disabled=true}}
async function lookupQcc(){const name=document.getElementById('subjectName').value.trim();if(!name){qccStatus.textContent='请先填写客户/企业名称。';return}qccLookupBtn.disabled=true;qccStatus.textContent='正在读取基本工商、工商变更、立案、开庭及专利信息…';try{const res=await fetch('/qcc/lookup',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({company_name:name})});const data=await res.json();if(!res.ok)throw new Error(data.error||'企查查读取失败');enterpriseData=data.enterprise_data||null;enterpriseDossier=data.enterprise_dossier||null;if(!enterpriseData)throw new Error('企查查未返回可导入信息');document.getElementById('subjectName').value=enterpriseData.company_name||name;if(!document.getElementById('industry').value)document.getElementById('industry').value=enterpriseData.industry||'';if(!document.getElementById('businessScope').value)document.getElementById('businessScope').value=enterpriseData.business_scope||'';qccStatus.textContent=qccSummary(enterpriseData,enterpriseDossier)}catch(err){enterpriseData=null;enterpriseDossier=null;qccStatus.textContent=err.message}finally{qccLookupBtn.disabled=false}}
qccLookupBtn.onclick=lookupQcc;document.getElementById('qccOpen').onclick=()=>{const name=document.getElementById('subjectName').value.trim();window.open(name?`https://www.qcc.com/web/search?key=${encodeURIComponent(name)}`:'https://www.qcc.com','_blank','noopener')};loadQccStatus();
document.getElementById('form').addEventListener('submit',async e=>{e.preventDefault();const files=[...folder.files];if(!files.length){statusEl.textContent='请先选择客户文件夹。';return}const fd=new FormData();for(const file of files)fd.append('file',file,file.webkitRelativePath||file.name);fd.append('folder_name',rootName());fd.append('passwords',document.getElementById('passwords').value||'');fd.append('underwriting_profile',JSON.stringify({borrower_type:document.getElementById('borrowerType').value,subject_name:document.getElementById('subjectName').value,industry:document.getElementById('industry').value,business_scope:document.getElementById('businessScope').value,business_description:document.getElementById('businessDescription').value,target_loan_amount:document.getElementById('targetLoanAmount').value,target_loan_term:document.getElementById('targetLoanTerm').value,existing_monthly_payment:document.getElementById('existingMonthlyPayment').value,enterprise_data:enterpriseData,enterprise_dossier:enterpriseDossier}));submitBtn.disabled=true;setDownloads(false);setProgress(0);result.innerHTML='<div class="empty">正在自动分类、校验识别质量并生成客户尽调报告，请稍候。</div>';try{const start=await fetch('/analyze/start',{method:'POST',body:fd});const started=await start.json();if(!start.ok)throw new Error(started.error||'提交失败');currentJobId=started.job_id;while(true){const res=await fetch(`/progress?job_id=${encodeURIComponent(currentJobId)}`);const job=await res.json();if(!res.ok)throw new Error(job.error||'读取进度失败');setProgress(job.percent||0);statusEl.textContent=`${job.percent||0}%  ${job.message||'处理中'}`;if(job.status==='done'){lastData=job.result;setDownloads(true);setProgress(100);render(job.result);statusEl.textContent='客户尽调分析完成。';break}if(job.status==='error')throw new Error(job.error||job.message||'分析失败');await new Promise(r=>setTimeout(r,1000))}}catch(err){statusEl.textContent=err.message;debug.textContent=err.stack||String(err)}finally{submitBtn.disabled=false}});
function render(data){const m=data.metrics||{},u=data.underwriting||{};document.getElementById('mRisk').textContent=u.decision||data.risk||'-';document.getElementById('mLoan').textContent=money(m.loan_balance);document.getElementById('mIncome').textContent=money(m.valid_income);document.getElementById('mAvg').textContent=money(m.avg_income);result.innerHTML=data.report_html;debug.textContent=`征信文件：${m.credit_count||0}\n流水文件：${m.flow_file_count||0}\n财务文件：${m.financial_file_count||0}\n唯一流水：${m.transaction_count||0} 笔\n跨文件重复：${m.duplicate_count||0} 笔\n预审建议：${u.decision||'-'}\n处理异常：${(data.errors||[]).length} 个`}
async function download(format){if(!currentJobId||!lastData)return;statusEl.textContent='正在生成下载文件...';const res=await fetch('/export',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({job_id:currentJobId,format})});if(!res.ok){const e=await res.json();statusEl.textContent=e.error||'下载失败';return}const blob=await res.blob();const match=/filename\*=UTF-8''([^;]+)/i.exec(res.headers.get('Content-Disposition')||'');const name=match?decodeURIComponent(match[1]):`综合分析报告.${format}`;const url=URL.createObjectURL(blob),a=document.createElement('a');a.href=url;a.download=name;document.body.appendChild(a);a.click();a.remove();URL.revokeObjectURL(url);statusEl.textContent=`已生成：${name}`}
document.getElementById('pdfBtn').onclick=()=>download('pdf');document.getElementById('wordBtn').onclick=()=>download('word');document.getElementById('excelBtn').onclick=()=>download('excel');document.getElementById('printBtn').onclick=()=>window.print();document.getElementById('resetBtn').onclick=()=>{document.getElementById('form').reset();currentJobId=null;lastData=null;enterpriseData=null;enterpriseDossier=null;qccStatus.textContent='未读取企业尽调信息。';setDownloads(false);setProgress(0);updateFiles();statusEl.textContent='请选择客户文件夹。';result.innerHTML='<div class="empty">选择客户文件夹后，这里会显示征信、流水与综合风险提示。</div>';debug.textContent='等待分析。'};setDownloads(false);
</script></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def send_json(self, data: dict, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/qcc/status":
            self.send_json(qcc_mcp_status())
            return
        if parsed.path == "/progress":
            job_id = (parse_qs(parsed.query).get("job_id") or [""])[0]
            job = get_job(job_id)
            self.send_json(job or {"error": "任务不存在"}, 200 if job else 404)
            return
        if parsed.path in {"/", "/comprehensive"}:
            body = INDEX.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_error(404)

    def do_POST(self) -> None:
        if self.path == "/qcc/lookup":
            try:
                length = int(self.headers.get("Content-Length") or "0")
                payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                if not isinstance(payload, dict):
                    raise ValueError("企查查查询参数格式不正确。")
                enterprise_data, enterprise_dossier = fetch_qcc_enterprise_dossier(payload.get("company_name") or "")
                self.send_json({"enterprise_data": enterprise_data, "enterprise_dossier": enterprise_dossier})
            except Exception as exc:
                self.send_json({"error": str(exc)}, 400)
            return
        if self.path == "/export":
            try:
                length = int(self.headers.get("Content-Length") or "0")
                payload = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
                job = get_job(normalize_text(payload.get("job_id")))
                if job.get("status") != "done" or not job.get("result"):
                    raise ValueError("综合分析任务尚未完成。")
                content, filename, content_type = build_export(job["result"], payload.get("format") or "")
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(content)))
                self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(filename)}")
                self.end_headers()
                self.wfile.write(content)
            except Exception as exc:
                self.send_json({"error": str(exc), "trace": traceback.format_exc()}, 500)
            return
        if self.path != "/analyze/start":
            self.send_error(404)
            return
        try:
            form = cgi.FieldStorage(fp=self.rfile, headers=self.headers, environ={"REQUEST_METHOD": "POST"})
            if "file" not in form:
                raise ValueError("未收到文件夹内容。")
            items = form["file"] if isinstance(form["file"], list) else [form["file"]]
            job_id = uuid.uuid4().hex
            job_dir = UPLOADS / job_id
            job_dir.mkdir(parents=True, exist_ok=True)
            manifest = []
            used_names = set()
            for idx, item in enumerate(items, start=1):
                if not getattr(item, "filename", None):
                    continue
                relative = str(item.filename).replace("\\", "/")
                original_name = PurePosixPath(relative).name or f"upload-{idx}"
                saved_name = original_name
                counter = 1
                while saved_name in used_names:
                    saved_name = f"{Path(original_name).stem}-{counter}{Path(original_name).suffix}"
                    counter += 1
                used_names.add(saved_name)
                path = job_dir / saved_name
                path.write_bytes(item.file.read())
                manifest.append({"path": str(path), "name": original_name, "relative_path": relative, "status": "等待分类"})
            if not manifest:
                raise ValueError("文件夹中没有可读取的文件。")
            folder_name = normalize_text(form.getfirst("folder_name", "")) or "客户文件夹"
            passwords = flow.parse_passwords(form.getfirst("passwords", ""))
            try:
                underwriting_profile = json.loads(form.getfirst("underwriting_profile", "{}") or "{}")
                if not isinstance(underwriting_profile, dict):
                    underwriting_profile = {}
            except (TypeError, ValueError, json.JSONDecodeError):
                underwriting_profile = {}
            set_job(job_id, status="queued", percent=0, message=f"已接收 {len(manifest)} 个文件")
            thread = threading.Thread(target=run_comprehensive_job, args=(job_id, manifest, folder_name, passwords, underwriting_profile), daemon=True)
            thread.start()
            self.send_json({"job_id": job_id, "status": "queued"})
        except Exception as exc:
            self.send_json({"error": str(exc), "trace": traceback.format_exc()}, 500)

    def log_message(self, format, *args):
        return


if __name__ == "__main__":
    port = int(__import__("os").environ.get("PORT", "8792"))
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"本地综合分析平台：http://127.0.0.1:{port}/comprehensive", flush=True)
    server.serve_forever()
