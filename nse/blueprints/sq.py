"""
nse/blueprints/sq.py  — Service Quotations blueprint  (/ops/sq/*)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Handles the full lifecycle of sales quotations for all service types
(AMC / NOC / Refilling / Emergency).

This is distinct from the existing Quotation model (which handles
material-replacement quotes during active AMC visits).
"""
from datetime import datetime

from flask import (Blueprint, render_template, request, redirect,
                   url_for, flash, abort, send_file)
from flask_login import login_required, current_user

from ..extensions import db
from ..models import (ServiceQuotation, ServiceQuotationItem,
                      CustomerJourneyEvent, User, Contract,
                      RefillOrder, ServiceRequest, InventoryItem,
                      Enquiry, InquiryHistory, HealthCheckReport, AMCPlan)
from ..utils import staff_required, manager_required, notify, notify_team_leaders, whatsapp_url, public_url, qr_data_uri
from ..pdf_generator import generate_quotation_pdf
from ..email_service import send_quotation_email
import io

sq_bp = Blueprint("sq", __name__, url_prefix="/ops/sq")


@sq_bp.before_request
def _block_technicians():
    if current_user.is_authenticated and current_user.is_technician and not (current_user.is_manager or current_user.is_admin):
        flash("Quotations are managed by sales and operations.", "info")
        return redirect(url_for("admin.day_plan"))


# ─────────────────────────────────────────────────────────────────
# helpers
# ─────────────────────────────────────────────────────────────────

def _log_event(customer_id, event_type, description, ref_type=None, ref_id=None):
    if not customer_id:
        return
    ev = CustomerJourneyEvent(
        customer_id=customer_id,
        event_type=event_type,
        description=description,
        ref_type=ref_type,
        ref_id=ref_id,
        created_by_id=current_user.id if current_user.is_authenticated else None,
    )
    db.session.add(ev)


# ─────────────────────────────────────────────────────────────────
# List
# ─────────────────────────────────────────────────────────────────

@sq_bp.route("/")
@login_required
@staff_required
def list_quotations():
    status_filter = request.args.get("status", "")
    stype_filter  = request.args.get("stype", "")
    linked_filter = (request.args.get("linked") or "").strip().lower()

    q = ServiceQuotation.query.order_by(ServiceQuotation.created_at.desc())
    if status_filter:
        q = q.filter(ServiceQuotation.status == status_filter)
    if stype_filter:
        q = q.filter(ServiceQuotation.service_type == stype_filter)
    if linked_filter == "enquiry":
        q = q.filter(ServiceQuotation.inquiry_id.isnot(None))
    elif linked_filter == "amc":
        q = q.filter(db.or_(ServiceQuotation.contract_id.isnot(None), ServiceQuotation.service_type == "amc"))

    quotations = q.all()
    return render_template("admin/sq_list.html",
                           quotations=quotations,
                           status_filter=status_filter,
                           stype_filter=stype_filter,
                           linked_filter=linked_filter)


# ─────────────────────────────────────────────────────────────────
# New
# ─────────────────────────────────────────────────────────────────

@sq_bp.route("/new", methods=["GET", "POST"])
@login_required
@staff_required
def new_quotation():
    # Pre-fill from linked records if ?contract_id=X / ?sr_id=X / ?ro_id=X / ?customer_id=X
    contract = db.session.get(Contract, request.args.get("contract_id", type=int))
    sr       = db.session.get(ServiceRequest, request.args.get("sr_id", type=int))
    ro       = db.session.get(RefillOrder,    request.args.get("ro_id", type=int))
    cust_param = db.session.get(User, request.args.get("customer_id", type=int))

    # Pre-fill from a site survey (?from_survey=X) — client details only,
    # NO items auto-added. Engineer fills items manually.
    from_survey_id = request.args.get("from_survey", type=int)
    inquiry_id     = request.args.get("inquiry_id", type=int)
    inquiry        = db.session.get(Enquiry, inquiry_id) if inquiry_id else None

    prefill = {}
    if from_survey_id:
        prefill = {
            "customer_name":    request.args.get("prefill_name", ""),
            "customer_phone":   request.args.get("prefill_phone", ""),
            "customer_email":   request.args.get("prefill_email", ""),
            "project_name":     request.args.get("prefill_project", ""),
            "customer_address": request.args.get("prefill_address", ""),
        }
    elif cust_param:
        prefill = {
            "customer_name":    cust_param.name or "",
            "customer_phone":   cust_param.phone or "",
            "customer_email":   cust_param.email or "",
            "company_name":     cust_param.company_name or "",
            "gst_number":       cust_param.gst_number or "",
            "project_name":     f"{cust_param.company_name or cust_param.name} Site",
            "customer_address": cust_param.address or (f"{cust_param.area or ''}, {cust_param.city or ''}".strip(", ")),
            "customer_id":      cust_param.id,
        }
    elif contract:
        cu = contract.customer
        prefill = {
            "customer_name":    (cu.name if cu else contract.applicant_name) or "",
            "customer_phone":   (cu.phone if cu else contract.applicant_phone) or "",
            "customer_email":   (cu.email if cu else contract.applicant_email) or "",
            "company_name":     (cu.company_name if cu else "") or "",
            "gst_number":       (cu.gst_number if cu else "") or "",
            "project_name":     contract.site_name or "",
            "customer_address": (cu.address if cu and cu.address else contract.site_address) or "",
            "contract_id":      contract.id,
            "customer_id":      cu.id if cu else None,
        }
    elif inquiry:
        req_lower = (inquiry.service_requirement or "").lower()
        stype = "amc"
        if "refill" in req_lower:
            stype = "refilling"
        elif "noc" in req_lower:
            stype = "noc"
        elif "emergency" in req_lower or "repair" in req_lower or "hydrant" in req_lower:
            stype = "emergency"

        # Check if inquiry has a customer_id or phone matching a registered user profile
        cu = None
        if inquiry.customer_id:
            cu = db.session.get(User, inquiry.customer_id)
        elif inquiry.phone:
            cu = User.query.filter_by(phone=inquiry.phone.strip(), role="customer").first()

        prefill = {
            "customer_name":    (cu.name if cu else inquiry.name) or "",
            "customer_phone":   (cu.phone if cu else inquiry.phone) or "",
            "customer_email":   (cu.email if cu and cu.email else inquiry.email) or "",
            "company_name":     (cu.company_name if cu else "") or "",
            "gst_number":       (cu.gst_number if cu else "") or "",
            "project_name":     (f"{cu.company_name} Site" if cu and cu.company_name else f"{enquiry.name} Site ({enquiry.area or enquiry.city or 'Surat'})"),
            "customer_address": (cu.address if cu and cu.address else f"{enquiry.address or ''}{', ' + enquiry.area if enquiry.area else ''}{', ' + enquiry.city if enquiry.city else ''}".strip(", ")),
            "service_type":     stype,
            "inquiry_id":       inquiry.id,
            "customer_id":      cu.id if cu else None,
        }

    if request.method == "POST":
        f = request.form
        inquiry_id_form = f.get("inquiry_id", type=int) or inquiry_id
        sq = ServiceQuotation(
            service_type     = f.get("service_type", prefill.get("service_type", "amc")),
            customer_name    = f.get("customer_name", "").strip(),
            customer_phone   = f.get("customer_phone", "").strip(),
            customer_email   = f.get("customer_email", "").strip(),
            project_name     = f.get("project_name", "").strip(),
            customer_address = f.get("customer_address", "").strip(),
            gst_percent      = float(f.get("gst_percent") or 18),
            discount_amount  = max(0.0, float(f.get("discount_amount") or 0)),
            valid_days       = int(f.get("valid_days") or 7),
            notes            = f.get("notes", "").strip(),
            contract_id      = f.get("contract_id") or None,
            refill_order_id  = f.get("refill_order_id") or None,
            service_request_id = f.get("service_request_id") or None,
            inquiry_id       = inquiry_id_form or None,
            created_by_id    = current_user.id,
            status           = "draft",
        )
        # Link survey if this quote came from one
        survey_id_hidden = f.get("from_survey_id", type=int)

        # Link to customer User by client_id, phone (primary login method), or email
        client_id_form = f.get("client_id", type=int)
        cu = db.session.get(User, client_id_form) if client_id_form else None
        if not cu and sq.customer_phone:
            cu = User.query.filter_by(phone=sq.customer_phone.strip(), role="customer").first()
        if not cu and sq.customer_email:
            cu = User.query.filter_by(email=sq.customer_email.strip(), role="customer").first()
        if cu:
            sq.customer_id = cu.id
            # Auto-save any profile details entered here back to the customer profile forever
            form_company = f.get("company_name", "").strip()
            form_gst     = f.get("gst_number", "").strip()
            form_address = f.get("customer_address", "").strip()
            if form_company and not cu.company_name:
                cu.company_name = form_company
            if form_gst and not cu.gst_number:
                cu.gst_number = form_gst
            if form_address and not cu.address:
                cu.address = form_address
        sq.generate_number()
        db.session.add(sq)
        db.session.flush()

        # Parse line items (dynamic rows)
        descs = f.getlist("item_desc")
        cats  = f.getlist("item_category")
        units = f.getlist("item_unit")
        qtys  = f.getlist("item_qty")
        rates = f.getlist("item_rate")

        for i, desc in enumerate(descs):
            if not desc.strip():
                continue
            db.session.add(ServiceQuotationItem(
                quotation_id = sq.id,
                category     = cats[i] if i < len(cats) else "General",
                description  = desc.strip(),
                unit         = units[i] if i < len(units) else "Job",
                quantity     = max(0.0, float(qtys[i] or 1)) if i < len(qtys) else 1.0,
                rate         = max(0.0, float(rates[i] or 0)) if i < len(rates) else 0.0,
                sort_order   = i,
            ))

        # Link back to the survey that originated this quote
        if survey_id_hidden:
            from ..models import SystemCheckList as SCL
            sv = db.session.get(SCL, survey_id_hidden)
            if sv:
                sv.service_quotation_id = sq.id

        # Link back to inquiry if originated from an inquiry inspection
        if inquiry_id_form:
            inq = db.session.get(Enquiry, inquiry_id_form)
            if inq:
                inq.quotation_id = sq.id
                inq.status = "quotation_generated"
                db.session.add(InquiryHistory(
                    inquiry_id=inq.id,
                    action="Quotation Generated",
                    actor_id=current_user.id,
                    actor_name=current_user.name,
                    details=f"Quotation {sq.reference} generated based on inspection checklist."
                ))
                try:
                    notify_team_leaders(
                        title=f"Quotation Generated — {inq.ref_code}",
                        body=f"Quotation {sq.reference} generated for {inq.name}. Ready for customer dispatch.",
                        link=url_for("sq.detail_quotation", sq_id=sq.id)
                    )
                except Exception:
                    pass

        _log_event(sq.customer_id, "quote_requested",
                   f"Quotation {sq.reference} created as draft by {current_user.name}",
                   "service_quotation", sq.id)
        db.session.commit()
        flash(f"Quotation {sq.reference} created.", "success")
        return redirect(url_for("sq.detail_quotation", sq_id=sq.id))

    inventory = InventoryItem.query.filter_by(active=True)\
        .order_by(InventoryItem.category, InventoryItem.name).all()
    # #1 — Project dropdown: existing contracts staff can pick to auto-fill the
    # client details (and link the quote + power price history #10c).
    projects = Contract.query.order_by(Contract.created_at.desc()).all()
    customers = User.query.filter_by(role="customer").order_by(User.name.asc()).all()
    fshcr_defects = []
    if contract:
        fshcr = (HealthCheckReport.query.filter_by(contract_id=contract.id)
                 .order_by(HealthCheckReport.created_at.desc()).first())
        if fshcr:
            fshcr_defects = fshcr.get_detected_defects()
    hr_id = request.args.get("health_report_id", type=int)
    if hr_id and not fshcr_defects:
        fshcr = db.session.get(HealthCheckReport, hr_id)
        if fshcr:
            fshcr_defects = fshcr.get_detected_defects()

    return render_template("admin/sq_new.html",
                           contract=contract, sr=sr, ro=ro,
                           inventory=inventory, prefill=prefill,
                           projects=projects, customers=customers,
                           from_survey_id=from_survey_id,
                           inquiry=inquiry,
                           fshcr_defects=fshcr_defects)


# --------------------------------------------------------------------------- #
# Customer Profile Lookup (auto-fetch customer info by phone or email)
# --------------------------------------------------------------------------- #
@sq_bp.route("/lookup-customer")
@login_required
@staff_required
def lookup_customer():
    phone = (request.args.get("phone") or "").strip()
    email = (request.args.get("email") or "").strip()
    u = None
    if phone:
        clean_phone = phone.replace(" ", "").replace("-", "")
        if clean_phone.startswith("+91"):
            clean_phone = clean_phone[3:]
        elif clean_phone.startswith("0") and len(clean_phone) == 11:
            clean_phone = clean_phone[1:]
        u = User.query.filter(
            (User.phone == phone) | (User.phone == clean_phone) | (User.phone.endswith(clean_phone[-10:] if len(clean_phone)>=10 else clean_phone)),
            User.role == "customer"
        ).first()
    if not u and email:
        u = User.query.filter_by(email=email, role="customer").first()

    if u:
        return {
            "found": True,
            "id": u.id,
            "name": u.name or "",
            "phone": u.phone or "",
            "email": u.email or "",
            "company_name": u.company_name or "",
            "gst_number": u.gst_number or "",
            "address": u.address or (f"{u.area or ''}, {u.city or ''}".strip(", ")),
            "area": u.area or "",
            "city": u.city or "",
        }
    return {"found": False}


# --------------------------------------------------------------------------- #
# #10c — Historical rate hint. Returns the rate(s) an item was previously quoted
# to a specific client, from BOTH service quotations and visit-linked material
# quotations. Powers the faded "previously quoted to this client" line on the
# new-quotation form so pricing stays consistent.
# --------------------------------------------------------------------------- #
@sq_bp.route("/price-history")
@login_required
@staff_required
def price_history():
    q = (request.args.get("q") or "").strip()
    client_id = request.args.get("client_id", type=int)
    if len(q) < 3:
        return {"matches": []}
    like = f"%{q}%"
    matches = []

    sq_query = (db.session.query(ServiceQuotationItem, ServiceQuotation)
                .join(ServiceQuotation,
                      ServiceQuotationItem.quotation_id == ServiceQuotation.id)
                .filter(ServiceQuotationItem.description.ilike(like)))
    if client_id:
        sq_query = sq_query.filter(ServiceQuotation.customer_id == client_id)
    for item, quo in sq_query.order_by(ServiceQuotation.created_at.desc()).limit(8):
        matches.append({
            "rate": round(item.rate or 0, 2),
            "date": quo.created_at.strftime("%b %Y") if quo.created_at else "",
            "quote": quo.reference,
        })

    if client_id:
        from ..models import Quotation, QuotationItem
        mq = (db.session.query(QuotationItem, Quotation, Contract)
              .join(Quotation, QuotationItem.quotation_id == Quotation.id)
              .join(Contract, Quotation.contract_id == Contract.id)
              .filter(Contract.customer_id == client_id,
                      QuotationItem.description.ilike(like))
              .order_by(Quotation.created_at.desc()).limit(8))
        for item, quo, _c in mq:
            matches.append({
                "rate": round(item.unit_price or 0, 2),
                "date": quo.created_at.strftime("%b %Y") if quo.created_at else "",
                "quote": quo.reference,
            })

    seen, out = set(), []
    for m in matches:
        key = (m["rate"], m["date"])
        if key in seen:
            continue
        seen.add(key)
        out.append(m)
    return {"matches": out[:5]}


# ─────────────────────────────────────────────────────────────────
# Detail / Edit
# ─────────────────────────────────────────────────────────────────

@sq_bp.route("/<int:sq_id>", methods=["GET", "POST"])
@login_required
@staff_required
def detail_quotation(sq_id):
    sq = db.session.get(ServiceQuotation, sq_id) or abort(404)

    if request.method == "POST":
        action = request.form.get("action", "save")

        if action == "update_discount":
            try:
                disc = max(0.0, float(request.form.get("discount_amount") or 0))
            except (ValueError, TypeError):
                disc = 0.0
            sq.discount_amount = disc
            db.session.commit()
            flash(f"Discount updated to ₹{sq.discount:,.2f}.", "success")
            return redirect(url_for("sq.detail_quotation", sq_id=sq.id))

        if action == "add_amc":
            plan_id = request.form.get("amc_plan_id", type=int)
            plan = db.session.get(AMCPlan, plan_id) if plan_id else None
            raw_rate = (request.form.get("amc_rate") or "").strip()
            try:
                rate = float(raw_rate) if raw_rate else (float(plan.price) if plan and plan.price else 24000.0)
            except (ValueError, TypeError):
                rate = float(plan.price) if plan and plan.price else 24000.0
            sq.service_type = "amc"
            for it in list(sq.items):
                if it.unit == "Annual Contract" or it.category == "Annual Maintenance Contract":
                    db.session.delete(it)
            db.session.flush()
            plan_label = f"{plan.name} ({plan.visits_per_year} visits/yr)" if plan else "Standard Annual AMC Plan (4 Scheduled Visits)"
            db.session.add(ServiceQuotationItem(
                quotation_id=sq.id,
                category="Annual Maintenance Contract",
                description=f"Annual Fire Safety AMC — {plan_label}",
                unit="Annual Contract",
                quantity=1,
                rate=max(0.0, rate),
                sort_order=99,
            ))
            db.session.commit()
            flash(f"AMC ({plan_label}) added to {sq.reference}.", "success")
            return redirect(url_for("sq.detail_quotation", sq_id=sq.id))

        elif action == "remove_amc":
            sq.service_type = "inspection"
            for it in list(sq.items):
                if it.category == "Annual Maintenance Contract":
                    db.session.delete(it)
                elif it.unit == "Annual Contract":
                    it.unit = "Job"
                    it.rate = 4500.0
                    it.description = "Site Inspection & Fire Safety Servicing Scope"
            db.session.flush()
            remaining = ServiceQuotationItem.query.filter_by(quotation_id=sq.id).count()
            if remaining == 0:
                db.session.add(ServiceQuotationItem(
                    quotation_id=sq.id,
                    category="Core Service",
                    description="Site Inspection & Fire Safety Servicing Scope",
                    unit="Job",
                    quantity=1,
                    rate=4500.0,
                    sort_order=0,
                ))
            db.session.commit()
            flash(f"AMC removed — {sq.reference} is now a simple inspection/service quotation.", "info")
            return redirect(url_for("sq.detail_quotation", sq_id=sq.id))

        if action == "save":
            # Always editable by staff — no status restriction.
            # Log a revision entry in the activity history.
            old_total = sq.grand_total
            old_status = sq.status

            sq.customer_name    = request.form.get("customer_name", sq.customer_name).strip()
            sq.customer_phone   = request.form.get("customer_phone", sq.customer_phone or "").strip()
            sq.customer_email   = request.form.get("customer_email", sq.customer_email or "").strip()
            sq.project_name     = request.form.get("project_name", sq.project_name or "").strip()
            sq.customer_address = request.form.get("customer_address", sq.customer_address or "").strip()
            sq.gst_percent      = float(request.form.get("gst_percent") or sq.gst_percent)
            if "discount_amount" in request.form:
                sq.discount_amount = max(0.0, float(request.form.get("discount_amount") or 0))
            sq.valid_days       = int(request.form.get("valid_days") or sq.valid_days)
            sq.notes            = request.form.get("notes", sq.notes or "").strip()

            # Replace all items
            for item in sq.items:
                db.session.delete(item)
            db.session.flush()

            descs = request.form.getlist("item_desc")
            cats  = request.form.getlist("item_category")
            units = request.form.getlist("item_unit")
            qtys  = request.form.getlist("item_qty")
            rates = request.form.getlist("item_rate")

            for i, desc in enumerate(descs):
                if not desc.strip():
                    continue
                db.session.add(ServiceQuotationItem(
                    quotation_id = sq.id,
                    category     = cats[i] if i < len(cats) else "General",
                    description  = desc.strip(),
                    unit         = units[i] if i < len(units) else "Job",
                    quantity     = float(qtys[i] or 1) if i < len(qtys) else 1,
                    rate         = float(rates[i] or 0) if i < len(rates) else 0,
                    sort_order   = i,
                ))
            db.session.flush()

            # Log every edit as a revision in the activity history
            new_total = sq.grand_total
            change = ""
            if abs(new_total - old_total) > 0.01:
                change = f" — total changed from ₹{old_total:,.0f} to ₹{new_total:,.0f}"
            _log_event(sq.customer_id, "quote_sent",
                       f"Quotation {sq.reference} revised by {current_user.name}{change}",
                       "service_quotation", sq.id)
            db.session.commit()
            flash("Quotation updated.", "success")

        elif action == "send":
            # Auto-link customer account if missing
            if not sq.customer_id:
                phone = (sq.customer_phone or "").strip()
                email = (sq.customer_email or "").strip()
                u = None
                if phone:
                    u = User.query.filter_by(phone=phone).first()
                if not u and email:
                    u = User.query.filter_by(email=email).first()
                if u:
                    sq.customer_id = u.id

            # Generate PDF and email to customer
            pdf = generate_quotation_pdf(sq)
            if pdf and sq.customer_email:
                send_quotation_email(sq, pdf)
                sq.status = "sent"
                sq.sent_at = datetime.utcnow()
                if sq.customer_id:
                    notify(sq.customer_id, f"Quotation {sq.reference} sent",
                           f"Your quotation for {sq.project_name or sq.service_type.upper()} is ready.",
                           link=url_for("portal.service_quotation", sq_id=sq.id))
                _log_event(sq.customer_id, "quote_sent",
                           f"Quotation {sq.reference} emailed to {sq.customer_email}",
                           "service_quotation", sq.id)
                db.session.commit()
                flash(f"Quotation emailed to {sq.customer_email}.", "success")
            elif pdf:
                sq.status = "sent"
                sq.sent_at = datetime.utcnow()
                if sq.customer_id:
                    notify(sq.customer_id, f"Quotation {sq.reference} sent",
                           f"Your quotation for {sq.project_name or sq.service_type.upper()} is ready.",
                           link=url_for("portal.service_quotation", sq_id=sq.id))
                _log_event(sq.customer_id, "quote_sent",
                           f"Quotation {sq.reference} marked as sent",
                           "service_quotation", sq.id)
                db.session.commit()
                flash("Quotation marked as sent (no email — no customer email on file).", "warning")
            else:
                flash("PDF generation failed. Check server logs.", "danger")

        elif action == "respond_negotiation":
            sq.staff_response = request.form.get("staff_response", "").strip()
            if sq.customer_id:
                notify(sq.customer_id, f"Reply on {sq.reference} Negotiation",
                       f"Our team responded to your negotiation: '{sq.staff_response[:100]}'",
                       link=url_for("portal.service_quotation", sq_id=sq.id))
            _log_event(sq.customer_id, "negotiation_replied",
                       f"Team replied to negotiation on {sq.reference}: {sq.staff_response[:100]}",
                       "service_quotation", sq.id)
            db.session.commit()
            flash("Response saved and customer notified.", "success")

        elif action == "revise_send":
            # Revise line-item rates in place and re-send to the customer for a
            # fresh acceptance. Used to settle a negotiation_requested quote.
            sq.staff_response = request.form.get("staff_response", sq.staff_response or "").strip()
            for item in sq.items:
                raw = request.form.get(f"rate_{item.id}")
                if raw not in (None, ""):
                    try:
                        item.rate = max(0.0, float(raw))
                    except ValueError:
                        pass
            db.session.flush()
            pdf = generate_quotation_pdf(sq)
            sq.status = "sent"
            sq.sent_at = datetime.utcnow()
            sq.negotiation_note = None          # cleared; superseded by the revision
            if pdf and sq.customer_email:
                send_quotation_email(sq, pdf)
            if sq.customer_id:
                notify(sq.customer_id, f"Revised quotation {sq.reference}",
                       f"We've updated your quote to ₹{sq.grand_total:,.0f}. Please review and accept or reply.",
                       link=url_for("portal.service_quotation", sq_id=sq.id))
            _log_event(sq.customer_id, "quote_sent",
                       f"Revised quotation {sq.reference} re-sent (₹{sq.grand_total:,.0f})",
                       "service_quotation", sq.id)
            db.session.commit()
            flash(f"Revised quotation re-sent to the customer (₹{sq.grand_total:,.0f}).", "success")

        return redirect(url_for("sq.detail_quotation", sq_id=sq.id))

    journey = (CustomerJourneyEvent.query
               .filter_by(ref_type="service_quotation", ref_id=sq.id)
               .order_by(CustomerJourneyEvent.created_at.asc())
               .all()) if sq.customer_id else []

    # Ensure a no-login share link exists, then build the WhatsApp message.
    sq.ensure_token()
    db.session.commit()
    share_link = public_url("public.public_quote", token=sq.public_token)
    wa_message = (
        f"Namaste {sq.customer_name}, here is your fire-safety service quotation "
        f"from Northern Star Engineering ({sq.reference}) — total ₹{sq.grand_total:,.0f}. "
        f"Tap to view and pay easily (no login needed): {share_link}"
    )
    whatsapp_share = whatsapp_url(sq.customer_phone, wa_message)
    share_qr = qr_data_uri(share_link)

    whatsapp_creds_share = None
    if sq.is_paid and sq.customer_phone:
        creds_msg = (
            f"Namaste {sq.customer_name},\n"
            f"Your payment of ₹{sq.grand_total:,.0f} for {sq.reference} has been received and confirmed! Thank you.\n\n"
            f"Your Northern Star Customer Portal credentials:\n"
            f"• Portal Login: {public_url('auth.login')}\n"
            f"• Registered Mobile: {sq.customer_phone}\n"
            f"• Login Method: Enter your phone number to receive a 1-time secure OTP (no password needed)\n"
            + (f"• Review & sign your AMC agreement: {public_url('portal.agreement', contract_id=sq.contract_id)}\n" if sq.contract_id else f"• View your services: {public_url('portal.dashboard')}\n")
            + "Northern Star Engineering"
        )
        whatsapp_creds_share = whatsapp_url(sq.customer_phone, creds_msg)

    amc_plans = AMCPlan.query.filter_by(active=True).order_by(AMCPlan.price.asc()).all()
    linked_enquiry = Enquiry.query.filter_by(quotation_id=sq.id).first()
    if not linked_enquiry and getattr(sq, "inquiry_id", None):
        linked_enquiry = db.session.get(Enquiry, sq.inquiry_id)
    needs_repair = bool(
        linked_enquiry and (
            any(it.status in ("fail", "attention") for it in linked_enquiry.checklist_items)
            or linked_enquiry.repair_visits
        )
    )
    technicians = User.query.filter(User.role.in_(["technician", "admin"])).order_by(User.name).all()
    return render_template("admin/sq_detail.html", sq=sq, journey=journey,
                           share_link=share_link, whatsapp_share=whatsapp_share,
                           share_qr=share_qr, whatsapp_creds_share=whatsapp_creds_share,
                           amc_plans=amc_plans, linked_enquiry=linked_enquiry,
                           needs_repair=needs_repair, technicians=technicians)


@sq_bp.route("/<int:sq_id>/qr")
@login_required
@staff_required
def quotation_qr(sq_id):
    """Full-screen, print-friendly QR code for handing the tablet to a client
    on-site or printing and leaving it at the property (society notice board,
    reception desk, etc.) — scan to open the no-login quotation link."""
    sq = db.session.get(ServiceQuotation, sq_id) or abort(404)
    sq.ensure_token()
    db.session.commit()
    share_link = public_url("public.public_quote", token=sq.public_token)
    share_qr = qr_data_uri(share_link, box_size=10)
    return render_template("admin/sq_qr.html", sq=sq, share_link=share_link,
                           share_qr=share_qr)


# ─────────────────────────────────────────────────────────────────
# Edit / Revise — always editable by staff, full form, logs history
# ─────────────────────────────────────────────────────────────────

@sq_bp.route("/<int:sq_id>/edit", methods=["GET", "POST"])
@login_required
@staff_required
def edit_quotation(sq_id):
    sq = db.session.get(ServiceQuotation, sq_id) or abort(404)

    if request.method == "POST":
        old_total = sq.grand_total
        f = request.form
        sq.customer_name    = f.get("customer_name", sq.customer_name).strip()
        sq.customer_phone   = f.get("customer_phone", sq.customer_phone or "").strip()
        sq.customer_email   = f.get("customer_email", sq.customer_email or "").strip()
        sq.project_name     = f.get("project_name", sq.project_name or "").strip()
        sq.customer_address = f.get("customer_address", sq.customer_address or "").strip()
        sq.gst_percent      = max(0.0, float(f.get("gst_percent") or sq.gst_percent))
        sq.discount_amount  = max(0.0, float(f.get("discount_amount") or 0))
        sq.valid_days       = max(1, int(f.get("valid_days") or sq.valid_days))
        sq.notes            = f.get("notes", sq.notes or "").strip()

        for item in sq.items:
            db.session.delete(item)
        db.session.flush()

        descs = f.getlist("item_desc")
        cats  = f.getlist("item_category")
        units = f.getlist("item_unit")
        qtys  = f.getlist("item_qty")
        rates = f.getlist("item_rate")

        for i, desc in enumerate(descs):
            if not desc.strip():
                continue
            db.session.add(ServiceQuotationItem(
                quotation_id = sq.id,
                category     = cats[i] if i < len(cats) else "General",
                description  = desc.strip(),
                unit         = units[i] if i < len(units) else "Job",
                quantity     = max(0.0, float(qtys[i] or 1)) if i < len(qtys) else 1.0,
                rate         = max(0.0, float(rates[i] or 0)) if i < len(rates) else 0.0,
                sort_order   = i,
            ))
        db.session.flush()

        new_total = sq.grand_total
        if sq.inquiry_id:
            inq = db.session.get(Enquiry, sq.inquiry_id)
            if inq and inq.status == "checklist_submitted":
                inq.status = "quotation_generated"
                db.session.add(InquiryHistory(
                    inquiry_id=inq.id,
                    action="Quotation Generated",
                    actor_id=current_user.id,
                    actor_name=current_user.name,
                    details=f"Quotation {sq.reference} finalized (₹{new_total:,.0f}) after review/discount.",
                ))
        change = f" — total ₹{old_total:,.0f} → ₹{new_total:,.0f}" if abs(new_total - old_total) > 0.01 else ""
        _log_event(sq.customer_id, "quote_sent",
                   f"Quotation {sq.reference} revised by {current_user.name}{change}",
                   "service_quotation", sq.id)
        db.session.commit()
        flash(f"Quotation {sq.reference} updated. Review and re-send if needed.", "success")
        return redirect(url_for("sq.detail_quotation", sq_id=sq.id))

    inventory = InventoryItem.query.filter_by(active=True)\
        .order_by(InventoryItem.category, InventoryItem.name).all()
    return render_template("admin/sq_edit.html", sq=sq, inventory=inventory)


# ─────────────────────────────────────────────────────────────────
# Delete (only when it's safe — never once money or a contract activation
# has been tied to this quote; those must be cancelled/rejected instead)
# ─────────────────────────────────────────────────────────────────

@sq_bp.route("/<int:sq_id>/delete", methods=["POST"])
@login_required
@manager_required
def delete_quotation(sq_id):
    sq = db.session.get(ServiceQuotation, sq_id) or abort(404)

    if sq.is_paid:
        flash(f"{sq.reference} has a recorded payment and cannot be deleted.", "danger")
        return redirect(url_for("sq.detail_quotation", sq_id=sq.id))
    if sq.contract and sq.contract.status == "active":
        flash(f"{sq.reference} was used to activate {sq.contract.reference} and cannot be deleted.", "danger")
        return redirect(url_for("sq.detail_quotation", sq_id=sq.id))

    ref = sq.reference
    for item in sq.items:
        db.session.delete(item)
    db.session.delete(sq)
    db.session.commit()
    flash(f"{ref} deleted.", "success")
    return redirect(url_for("sq.list_quotations"))


# ─────────────────────────────────────────────────────────────────
# Mark payment received (manual confirmation — gateway-ready)
# ─────────────────────────────────────────────────────────────────

@sq_bp.route("/<int:sq_id>/mark-paid", methods=["POST"])
@login_required
@manager_required
def mark_paid(sq_id):
    sq = db.session.get(ServiceQuotation, sq_id) or abort(404)
    method = request.form.get("payment_method", sq.payment_method or "cash")
    reference = request.form.get("payment_reference", "").strip()

    sq.payment_status = "paid"
    sq.payment_method = method
    sq.payment_reference = reference or sq.payment_reference
    sq.payment_marked_at = datetime.utcnow()
    if sq.status in ("sent", "viewed", "negotiation_requested"):
        sq.status = "accepted"
        sq.responded_at = sq.responded_at or datetime.utcnow()

    # Cascade to a linked AMC contract's payment status.
    if sq.contract:
        sq.contract.payment_status = "paid"
        if not sq.contract.price or sq.contract.price == 0:
            sq.contract.price = int(sq.grand_total)
        sq.contract.lead_stage = "pending_agreement"
        if hasattr(sq.contract, "payment_date"):
            sq.contract.payment_date = datetime.utcnow()

    # Note A: Ensure customer account exists and credentials are active
    if not sq.customer_id:
        phone = (sq.customer_phone or "").strip()
        email = (sq.customer_email or "").strip()
        user = None
        if phone:
            user = User.query.filter_by(phone=phone).first()
        if not user and email:
            user = User.query.filter_by(email=email).first()
        if not user and phone:
            user = User(
                role="customer",
                name=sq.customer_name or f"Customer {phone[-4:]}",
                phone=phone,
                email=email or None,
                company_name=sq.project_name or None,
                address=sq.customer_address or None,
            )
            db.session.add(user)
            db.session.flush()
        if user:
            sq.customer_id = user.id

    if sq.contract and not sq.contract.customer_id and sq.customer_id:
        sq.contract.customer_id = sq.customer_id

    _log_event(sq.customer_id, "payment_received",
               f"Payment received for {sq.reference} (₹{sq.grand_total:,.0f}) via {sq.payment_method_label}",
               "service_quotation", sq.id)
    if sq.customer_id:
        _log_event(sq.customer_id, "credentials_issued",
                   f"Customer portal access issued for {sq.customer_name} ({sq.customer_phone}). Login via Mobile OTP.",
                   "service_quotation", sq.id)
    db.session.commit()

    try:
        from ..email_service import send_payment_confirmation
        send_payment_confirmation(sq, int(sq.grand_total), sq.payment_method_label)
    except Exception:
        pass

    if sq.customer_id:
        if sq.contract_id:
            notify(sq.customer_id, "Payment confirmed — sign your AMC agreement",
                   f"We've confirmed your payment of ₹{sq.grand_total:,.0f} for {sq.reference}. "
                   f"Please review and accept your AMC maintenance agreement to activate your contract.",
                   link=url_for("portal.agreement", contract_id=sq.contract_id))
        else:
            notify(sq.customer_id, "Payment received — thank you!",
                   f"We've recorded your payment of ₹{sq.grand_total:,.0f} for {sq.reference}.",
                   link=url_for("portal.service_quotation", sq_id=sq.id))
    flash(f"{sq.reference} marked as paid ({sq.payment_method_label}).", "success")
    return redirect(url_for("sq.detail_quotation", sq_id=sq.id))


# ─────────────────────────────────────────────────────────────────
# PDF download
# ─────────────────────────────────────────────────────────────────

@sq_bp.route("/<int:sq_id>/pdf")
@login_required
@staff_required
def download_pdf(sq_id):
    sq = db.session.get(ServiceQuotation, sq_id) or abort(404)
    pdf = generate_quotation_pdf(sq)
    if not pdf:
        abort(500)
    return send_file(
        io.BytesIO(pdf),
        mimetype="application/pdf",
        as_attachment=True,
        download_name=f"{sq.reference}.pdf",
    )
