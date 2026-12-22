"""Admin "Team Reports": Excel (and the supporting ticket PDFs) grouped by Partner, Reporting Manager, Client or Project code.

The workbook has three sheets:
  Summary  - one line per Partner / Reporting Manager / Client / Project code (people, records, amounts, status counts)
  Employee Months - one line per employee and payroll month (limit, submitted, stage amounts, status, IST times)
  Entries  - every expense entry behind those months (the supporting detail), with the name of the
             ticket PDF so it can be matched with the ZIP of supporting tickets."""
import io
import re
import zipfile
from typing import Optional

from bson import ObjectId
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse

from .common import (
    db, find_bucket, fmt_ist, now_utc, require_admin, safe_num, stage_amounts_for, to_utc,
)
from .reports import BUCKET_LABEL, _safe

GROUPS = {"partner": ("PartnerEmpCode", "Partner"), "manager": ("ReportingEmpCode", "ReportingEmpName"),
          "client": (None, None),   # client / project come from each expense entry, not from the employee
          "project": (None, None)}
LABEL = {"partner": "Partner", "manager": "Reporting Manager", "client": "Client", "project": "Project"}
MAX_TICKETS = 600
MAX_ZIP_BYTES = 200 * 1024 * 1024


def _clean(part: str, default: str = "NA") -> str:
    s = re.sub(r"[^A-Za-z0-9._ -]+", "_", str(part or "")).strip(" ._")
    return (s or default)[:60]


def ticket_filename(entry: dict) -> str:
    return "_".join([_clean(entry.get("date"), "nodate"), _clean(entry.get("project_id"), "proj"),
                     f"{safe_num(entry.get('amount')):.0f}", str(entry.get("_id"))[-6:]]) + ".pdf"


async def _read_ticket(file_id: str) -> Optional[bytes]:
    """Read one ticket PDF from GridFS (None when it no longer exists)."""
    from motor.motor_asyncio import AsyncIOMotorGridFSBucket
    try:
        stream = await AsyncIOMotorGridFSBucket(db()).open_download_stream(ObjectId(file_id))
        return await stream.read()
    except Exception:
        return None


def client_name(entry: dict) -> str:
    return " ".join(str(entry.get("client") or "").split()) or "Unassigned"


def client_key(entry: dict) -> str:
    return client_name(entry).upper()


def project_key(entry: dict) -> str:
    return " ".join(str(entry.get("project_id") or "").split()).upper() or "UNASSIGNED"


def project_name(entry: dict) -> str:
    return " ".join(str(entry.get("project_name") or "").split()) or "Unassigned"


# group_by values whose group is read from the entry itself: (key, display name)
ENTRY_GROUPS = {"client": (client_key, client_name), "project": (project_key, project_name)}


async def entry_options(group_by: str, partner: str = "", manager: str = "") -> list:
    """Clients / project codes found on submitted entries, narrowed to the chosen Partner / Reporting Manager."""
    key_of, name_of = ENTRY_GROUPS[group_by]
    q = {}
    if partner:
        q["PartnerEmpCode"] = partner.strip().upper()
    if manager:
        q["ReportingEmpCode"] = manager.strip().upper()
    match = {}
    if q:
        match = {"employeeId": {"$in": [e["EmpID"] async for e in db()["Employee_details"].find(q, {"EmpID": 1})]}}
    names, people = {}, {}
    for coll in ("OPE_data", "Reject_OPE_data"):
        async for d in db()[coll].find(match, {"employeeId": 1, "Data": 1}):
            for item in d.get("Data", []):
                for bucket in item.values():
                    for e in bucket if isinstance(bucket, list) else []:
                        names.setdefault(key_of(e), name_of(e))
                        people.setdefault(key_of(e), set()).add(d.get("employeeId"))
    return [{"code": k, "name": v, "employees": len(people[k])}
            for k, v in sorted(names.items(), key=lambda kv: (kv[0] if group_by == "project" else kv[1].lower()))]


async def group_options(group_by: str) -> list:
    code_f, name_f = GROUPS[group_by]
    out = {}
    async for e in db()["Employee_details"].find({}, {"EmpID": 1, code_f: 1, name_f: 1}):
        code = str(e.get(code_f) or "").strip().upper()
        if not code:
            continue
        o = out.setdefault(code, {"code": code, "name": e.get(name_f) or code, "employees": 0})
        o["employees"] += 1
    return sorted(out.values(), key=lambda x: str(x["name"]).lower())


async def manager_options(partner: str = "") -> list:
    """Reporting Managers that have employees under `partner` (all managers when no partner is chosen)."""
    q = {"PartnerEmpCode": partner.strip().upper()} if partner else {}
    out = {}
    async for e in db()["Employee_details"].find(q, {"EmpID": 1, "ReportingEmpCode": 1, "ReportingEmpName": 1}):
        code = str(e.get("ReportingEmpCode") or "").strip().upper()
        if not code:
            continue
        o = out.setdefault(code, {"code": code, "name": e.get("ReportingEmpName") or code, "employees": 0})
        o["employees"] += 1
    return sorted(out.values(), key=lambda x: str(x["name"]).lower())


async def collect(group_by: str, partner: str, manager: str, month: str, status: str, client: str = "",
                  project: str = "") -> dict:
    """Everything the three sheets (and the ZIP) need, built once.
    `partner` and `manager` narrow the employees; both are optional and can be combined."""
    code_f, name_f = GROUPS[group_by]
    by_entry = group_by in ENTRY_GROUPS
    key_of, name_of = ENTRY_GROUPS.get(group_by, (None, None))
    picked = {"client": client, "project": project}.get(group_by, "")
    wanted = " ".join(picked.split()).upper()
    q = {}
    if partner:
        q["PartnerEmpCode"] = partner.strip().upper()
    if manager:
        q["ReportingEmpCode"] = manager.strip().upper()
    emps = {e["EmpID"]: e async for e in db()["Employee_details"].find(q)}
    ids = list(emps)
    status_docs, ope, rej = [], {}, {}
    for i in range(0, len(ids), 300):
        chunk = ids[i:i + 300]
        status_docs += [s async for s in db()["Status"].find({"employeeId": {"$in": chunk}})]
        async for d in db()["OPE_data"].find({"employeeId": {"$in": chunk}}):
            ope[d["employeeId"]] = d
        async for d in db()["Reject_OPE_data"].find({"employeeId": {"$in": chunk}}):
            rej[d["employeeId"]] = d

    months, entries = [], []
    for s in status_docs:
        eid = s["employeeId"]
        emp = emps.get(eid, {})
        gcode = "" if by_entry else str(emp.get(code_f) or "").strip().upper() or "UNASSIGNED"
        gname = "" if by_entry else emp.get(name_f) or "Unassigned"
        for ps in s.get("approval_status", []):
            pm = ps.get("payroll_month")
            if month and pm != month:
                continue
            overall = ps.get("overall_status") or "pending"
            if status and overall != status:
                continue
            month_active = find_bucket(ope.get(eid), pm)
            month_rejected = find_bucket(rej.get(eid), pm)
            by_name = {(ps.get(l) or {}).get("level_name"): l for l in ("L1", "L2", "L3") if ps.get(l)}
            marks = []
            for l in ("L1", "L2", "L3"):
                info = ps.get(l) or {}
                if info.get("rejection_reason"):
                    marks.append(f"{info.get('level_name')} rejected: {info['rejection_reason']}")
                elif info.get("approval_remark") and info.get("status"):
                    marks.append(f"{info.get('level_name')}: {info['approval_remark']}")

            if by_entry:
                # one row per client / project for this employee-month, with only its own entries and amounts
                found = {}
                for e in month_active + month_rejected:
                    found.setdefault(key_of(e), name_of(e))
                parts = [(k, n, [e for e in month_active if key_of(e) == k],
                          [e for e in month_rejected if key_of(e) == k])
                         for k, n in found.items() if not wanted or k == wanted]
            else:
                parts = [(gcode, gname, month_active, month_rejected)]

            for code, name, active, rejected in parts:
                # latest approval recorded for this month: any approving level, HR's direct
                # approval, or an entry-level HR approval (older data has only that)
                stamps = [to_utc((ps.get(l) or {}).get("approved_date")) for l in ("L1", "L2", "L3")
                          if (ps.get(l) or {}).get("status")]
                stamps.append(to_utc(ps.get("hr_direct_approved_date")))
                stamps += [to_utc(e.get("hr_approved_date")) for e in active]
                stamps = [d for d in stamps if d]
                approved_at = fmt_ist(max(stamps)) if stamps else None
                sa = (None if by_entry else ps.get("stage_amounts")) or stage_amounts_for(ps, active, rejected)

                def amt(level_name):
                    lvl = by_name.get(level_name)
                    return sa.get(lvl, {}).get("approved_amount") if lvl else None

                submitted = round(sum(safe_num(e.get("original_amount", e.get("amount"))) for e in active + rejected), 2)
                months.append({
                    "group_code": code, "group_name": name, "employee_id": eid,
                    "employee_name": s.get("employeeName") or emp.get("Emp Name") or "", "payroll_month": pm,
                    "limit": ps.get("limit"), "submitted": submitted,
                    "current_total": round(sum(safe_num(e.get("amount")) for e in active), 2) if by_entry
                                     else ps.get("total_amount"),
                    "rm": None if ps.get("fixed_amount") else amt("Reporting Manager"),
                    "partner": amt("Partner"), "hr": amt("HR"),
                    "status": overall, "level": ps.get("current_level"),
                    "submitted_at": fmt_ist(ps.get("submission_date")), "approved_at": approved_at,
                    "remarks": " | ".join(marks), "fixed": bool(ps.get("fixed_amount")),
                })
                for where, bucket in (("Active", active), ("Rejected", rejected)):
                    for e in bucket:
                        entries.append({"group_code": code, "group_name": name, "employee_id": eid,
                                        "employee_name": s.get("employeeName") or emp.get("Emp Name") or "",
                                        "payroll_month": pm, "where": where, "e": e})
    if by_entry:
        names = {}     # one display name per code, even if entries spell it differently
        for r in months + entries:
            r["group_name"] = names.setdefault(r["group_code"], r["group_name"])
    months.sort(key=lambda r: (str(r["group_name"]).lower(), r["employee_id"], r["payroll_month"] or ""))
    entries.sort(key=lambda r: (str(r["group_name"]).lower(), r["employee_id"], r["payroll_month"] or "",
                                str(r["e"].get("date") or "")))
    return {"group_by": group_by, "months": months, "entries": entries, "month": month,
            "partner": partner, "manager": manager, "status": status,
            "client": wanted if group_by == "client" else "", "project": wanted if group_by == "project" else ""}


def summarize(data: dict) -> list:
    groups = {}
    for r in data["months"]:
        g = groups.setdefault((r["group_code"], r["group_name"]), {
            "employees": set(), "records": 0, "submitted": 0.0, "hr": 0.0,
            "approved": 0, "pending": 0, "rejected": 0, "partial": 0})
        g["employees"].add(r["employee_id"])
        g["records"] += 1
        g["submitted"] += safe_num(r["submitted"])
        g["hr"] += safe_num(r["hr"])
        g[r["status"] if r["status"] in ("approved", "pending", "rejected", "partial") else "pending"] += 1
    return [{"code": k[0], "name": k[1], **{**v, "employees": len(v["employees"])}}
            for k, v in sorted(groups.items(), key=lambda kv: str(kv[0][1]).lower())]


def preview(data: dict) -> dict:
    tickets = sum(1 for x in data["entries"] if x["e"].get("ticket_pdf"))
    per_month = {}
    for x in data["entries"]:
        if x["e"].get("ticket_pdf"):
            per_month[x["payroll_month"]] = per_month.get(x["payroll_month"], 0) + 1
    by_month = [{"month": k, "tickets": v, "parts": -(-v // MAX_TICKETS)}
                for k, v in sorted(per_month.items(), key=lambda kv: str(kv[0]))]
    return {"groups": len(summarize(data)), "employees": len({r["employee_id"] for r in data["months"]}),
            "records": len(data["months"]), "entries": len(data["entries"]), "tickets": tickets,
            "ticket_limit": MAX_TICKETS, "ticket_months": by_month,
            "submitted_amount": round(sum(safe_num(r["submitted"]) for r in data["months"]), 2)}


def build_workbook(data: dict, generated_by: str) -> bytes:
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    label = LABEL[data["group_by"]]
    head_fill, head_font = PatternFill("solid", fgColor="14245C"), Font(bold=True, color="FFFFFF")
    wb = openpyxl.Workbook()

    def sheet(ws, columns, rows):
        for ci, (title, _k, w) in enumerate(columns, start=1):
            c = ws.cell(row=1, column=ci, value=title)
            c.fill, c.font = head_fill, head_font
            c.alignment = Alignment(wrap_text=True, vertical="center")
            ws.column_dimensions[get_column_letter(ci)].width = w
        for ri, row in enumerate(rows, start=2):
            for ci, (_t, k, _w) in enumerate(columns, start=1):
                v = row.get(k)
                ws.cell(row=ri, column=ci, value=_safe(v) if isinstance(v, str) else v)
        ws.freeze_panes = "A2"
        if rows:
            ws.auto_filter.ref = ws.dimensions

    ws = wb.active
    ws.title = "Summary"
    ws["A1"] = f"OPE report by {label}"
    ws["A1"].font = Font(bold=True, size=14)
    client_part = f"Client: {data.get('client') or 'All'}   |   " if data["group_by"] == "client" else ""
    if data["group_by"] == "project":
        client_part = f"Project code: {data.get('project') or 'All'}   |   "
    ws["A2"] = (client_part + f"Partner: {data['partner'] or 'All'}   |   Reporting Manager: {data['manager'] or 'All'}   |   "
                f"Payroll month: {data['month'] or 'All months'}   |   Status: {BUCKET_LABEL.get(data['status'], 'All')}   |   "
                f"Generated {fmt_ist(now_utc())} by {generated_by}")
    cols = [(label + " code", "code", 14), (label, "name", 30), ("Employees", "employees", 12), ("Records", "records", 10),
            ("Submitted amount (INR)", "submitted", 22), ("HR approved amount (INR)", "hr", 24),
            ("Approved", "approved", 11), ("Pending", "pending", 10), ("Rejected", "rejected", 10),
            ("Partially approved", "partial", 18)]
    skip = 1 if data["group_by"] == "client" else 0     # clients have no separate code column
    cols = cols[skip:]
    rows = summarize(data)
    for ci, (title, _k, w) in enumerate(cols, start=1):
        c = ws.cell(row=4, column=ci, value=title)
        c.fill, c.font = head_fill, head_font
        ws.column_dimensions[get_column_letter(ci)].width = w
    for ri, r in enumerate(rows, start=5):
        for ci, (_t, k, _w) in enumerate(cols, start=1):
            v = r[k]
            ws.cell(row=ri, column=ci, value=round(v, 2) if isinstance(v, float) else (_safe(v) if isinstance(v, str) else v))
    tot = len(rows) + 5
    ws.cell(row=tot, column=2 - skip, value="Total").font = Font(bold=True)
    for ci in range(3 - skip, len(cols) + 1):
        col = get_column_letter(ci)
        ws.cell(row=tot, column=ci, value=f"=SUM({col}5:{col}{tot - 1})").font = Font(bold=True)

    code_col = [] if skip else [(label + " code", "group_code", 14)]
    sheet(wb.create_sheet("Employee Months"), code_col + [
        (label, "group_name", 28), ("Employee ID", "employee_id", 13),
        ("Employee Name", "employee_name", 28), ("Payroll Month", "payroll_month", 28), ("OPE Limit (INR)", "limit", 14),
        ("Submitted (INR)", "submitted", 15), ("Current Total (INR)", "current_total", 17),
        ("Reporting Manager Approved (INR)", "rm", 20), ("Partner Approved (INR)", "partner", 18),
        ("HR Approved (INR)", "hr", 16), ("Status", "status_label", 18), ("Pending At", "level", 12),
        ("Submitted (IST)", "submitted_at", 22), ("Approved Date (IST)", "approved_at", 22),
        ("Remarks", "remarks", 50)],
        [{**r, "status_label": BUCKET_LABEL.get(r["status"], r["status"])} for r in data["months"]])

    ent_rows = []
    for x in data["entries"]:
        e = x["e"]
        st = (e.get("status") or "").lower()
        ent_rows.append({
            "group_code": x["group_code"], "group_name": x["group_name"], "employee_id": x["employee_id"],
            "employee_name": x["employee_name"], "payroll_month": x["payroll_month"], "date": e.get("date"),
            "client": e.get("client"), "project_id": e.get("project_id"), "project_name": e.get("project_name"),
            "project_type": e.get("project_type"), "from": e.get("location_from"), "to": e.get("location_to"),
            "mode": e.get("travel_mode"), "original": safe_num(e.get("original_amount", e.get("amount"))),
            "amount": safe_num(e.get("amount")), "remarks": e.get("remarks"),
            "status": "Rejected" if x["where"] == "Rejected" else st.capitalize(),
            "approved_by": e.get("approver_name") or e.get("approved_by"),
            "approved_at": fmt_ist(e.get("hr_approved_date") or e.get("approved_date")), "approval_remark": e.get("approval_remark"),
            "rejected_by": e.get("rejector_name") or e.get("rejected_by"), "rejected_at": fmt_ist(e.get("rejected_date")),
            "rejection_reason": e.get("rejection_reason"),
            "ticket": "Yes" if e.get("ticket_pdf") else "No",
            "ticket_file": ticket_filename(e) if e.get("ticket_pdf") else "",
            "submitted_at": fmt_ist(e.get("submitted_time") or e.get("created_time")),
        })
    sheet(wb.create_sheet("Entries (supporting)"), code_col + [
        (label, "group_name", 26), ("Employee ID", "employee_id", 13),
        ("Employee Name", "employee_name", 26), ("Payroll Month", "payroll_month", 26), ("Date", "date", 12),
        *([] if skip else [("Client", "client", 22)]), ("Project ID", "project_id", 14), ("Project Name", "project_name", 24),
        ("Type", "project_type", 14), ("From", "from", 16), ("To", "to", 16), ("Mode", "mode", 16),
        ("Submitted (INR)", "original", 15), ("Current (INR)", "amount", 14), ("Remarks", "remarks", 28),
        ("Status", "status", 12), ("Approved By", "approved_by", 22), ("Approved (IST)", "approved_at", 22),
        ("Approval Remark", "approval_remark", 28), ("Rejected By", "rejected_by", 22), ("Rejected (IST)", "rejected_at", 22),
        ("Rejection Reason", "rejection_reason", 30), ("Ticket PDF", "ticket", 11), ("Ticket file (in ZIP)", "ticket_file", 36),
        ("Submitted At (IST)", "submitted_at", 22)], ent_rows)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


async def build_tickets_zip(data: dict, part: int = 1) -> tuple:
    """-> (zip bytes, included, skipped_notes). Files are stored as
    <Partner|Manager>/<EmpID_Name>/<Month>/<ticket file>.
    `part` (1-based) selects a slice of MAX_TICKETS tickets so any selection can be
    downloaded completely, one part at a time."""
    buf = io.BytesIO()
    notes, included, total = [], 0, 0
    with_ticket = [x for x in data["entries"] if x["e"].get("ticket_pdf")]
    start = (max(part, 1) - 1) * MAX_TICKETS
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as z:
        for x in with_ticket[start:start + MAX_TICKETS]:
            e = x["e"]
            fid = e.get("ticket_pdf")
            blob = await _read_ticket(str(fid))
            if blob is None:
                notes.append(f"Missing in storage: {x['employee_id']} {x['payroll_month']} {ticket_filename(e)}")
                continue
            total += len(blob)
            if total > MAX_ZIP_BYTES:
                notes.append("Size limit reached - narrow the month/person to get the rest.")
                break
            folder = f"{x['group_code']} {x['group_name']}" if data["group_by"] == "project" else x["group_name"]
            path = "/".join([_clean(folder), _clean(f"{x['employee_id']}_{x['employee_name']}"),
                             _clean(x["payroll_month"]), ticket_filename(e)])
            z.writestr(path, blob)
            included += 1
        z.writestr("README.txt",
                   f"Supporting tickets - {LABEL[data['group_by']]} wise\n"
                   f"Payroll month: {data['month'] or 'All months'}\nPart: {part}\nFiles: {included}\n\n"
                   "Each file name matches the 'Ticket file (in ZIP)' column of the Excel report.\n"
                   + ("\n".join(notes) if notes else "No files were skipped."))
    return buf.getvalue(), included, notes


def _scope(group_by: str, person: str, partner: str, manager: str):
    """`person` is the older single-person filter: it means a partner in partner-wise mode and a
    reporting manager in manager-wise mode. Explicit partner / manager values win."""
    if person and group_by == "partner" and not partner:
        partner = person
    if person and group_by == "manager" and not manager:
        manager = person
    return partner.strip().upper(), manager.strip().upper()


def _tag(group_by: str, partner: str, manager: str, month: str, ext: str, picked: str = "") -> str:
    who = f"{_clean(picked or 'all')}_" if group_by in ENTRY_GROUPS else ""
    name = f"OPE_{group_by}_wise_{who}{_clean(partner or 'all')}_{_clean(manager or 'all')}_{_clean(month or 'all_months')}.{ext}"
    return name.replace(" ", "_")


def build_router(get_current_user) -> APIRouter:
    r = APIRouter()

    def code(u) -> str:
        return str(u["employee_code"]).strip().upper()

    def check(group_by: str):
        if group_by not in GROUPS:
            raise HTTPException(status_code=400, detail="group_by must be 'partner', 'manager', 'client' or 'project'")

    @r.get("/api/admin/team-report/options")
    async def options(group_by: str = Query("partner"), partner: str = "", manager: str = "",
                      u=Depends(get_current_user)):
        """Partners, plus the Reporting Managers under the chosen partner (all managers if none chosen)."""
        await require_admin(code(u))
        check(group_by)
        found = await entry_options(group_by, partner, manager) if group_by in ENTRY_GROUPS else []
        return {"people": found if group_by in ENTRY_GROUPS else await group_options(group_by),
                "partners": await group_options("partner"), "managers": await manager_options(partner),
                "clients": found if group_by == "client" else [],
                "projects": found if group_by == "project" else []}

    @r.get("/api/admin/team-report/preview")
    async def preview_ep(group_by: str = Query("partner"), person: str = "", partner: str = "", manager: str = "",
                         month: str = "", status: str = "", client: str = "", project: str = "",
                         u=Depends(get_current_user)):
        await require_admin(code(u))
        check(group_by)
        p, m = _scope(group_by, person, partner, manager)
        return preview(await collect(group_by, p, m, month, status, client, project))

    @r.get("/api/admin/team-report/excel")
    async def excel(group_by: str = Query("partner"), person: str = "", partner: str = "", manager: str = "",
                    month: str = "", status: str = "", client: str = "", project: str = "",
                         u=Depends(get_current_user)):
        await require_admin(code(u))
        check(group_by)
        p, m = _scope(group_by, person, partner, manager)
        data = await collect(group_by, p, m, month, status, client, project)
        if not data["months"]:
            raise HTTPException(status_code=404, detail="No records match these filters")
        blob = build_workbook(data, code(u))
        return StreamingResponse(
            io.BytesIO(blob), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f'attachment; filename="{_tag(group_by, p, m, month, "xlsx", data["client"] or data["project"])}"'})

    @r.get("/api/admin/team-report/tickets")
    async def tickets(group_by: str = Query("partner"), person: str = "", partner: str = "", manager: str = "",
                      month: str = "", status: str = "", part: int = 1, client: str = "", project: str = "",
                      u=Depends(get_current_user)):
        await require_admin(code(u))
        check(group_by)
        p, m = _scope(group_by, person, partner, manager)
        data = await collect(group_by, p, m, month, status, client, project)
        if not any(x["e"].get("ticket_pdf") for x in data["entries"]):
            raise HTTPException(status_code=404, detail="No ticket PDFs are attached to the selected entries")
        blob, included, notes = await build_tickets_zip(data, part)
        fname = _tag(group_by, p, m, month, "zip", data["client"] or data["project"])
        if part > 1:
            fname = fname[:-4] + f"_part{part}.zip"
        return StreamingResponse(
            io.BytesIO(blob), media_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{fname}"',
                     "X-Tickets-Included": str(included), "X-Tickets-Skipped": str(len(notes))})

    return r
