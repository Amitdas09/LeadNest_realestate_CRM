"""Sauvage Homes (Spartex Digital brief): three properties, each with its own WhatsApp question flow.

Apply with:  python -m app.cli seed-sauvage   (safe to run again; --overwrite resets the flows)

Assumptions where the brief is ambiguous (all editable in Forms & flows):
- Dia di Reis and Tres Beleza follow their own sections; Casa Amigos has no branching in its section,
  so the general "additional conditional questions" (section 4) are used for it.
- Unconfirmed facts (Casa Amigos possession, Tres Beleza availability) are kept in the CRM description
  only and are NOT shown to customers until the sales team confirms them on the Properties page.
"""

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Property, QuestionFlow

TEAM: dict[str, Any] = {"team_option": True, "allow_text": True}


def _o(id_: str, title: str, value: str, next_: str | None = None, desc: str | None = None,
       brochure: bool = False, reply: str | None = None) -> dict[str, Any]:
    o: dict[str, Any] = {"id": id_, "title": title, "value": value}
    if next_:
        o["next"] = next_
    if desc:
        o["description"] = desc
    if brochure:
        o["send_brochure"] = True
    if reply:
        o["reply"] = reply
    return o


def _q(key: str, label: str, prompt: str, options: list[dict[str, Any]], **extra: Any) -> dict[str, Any]:
    return {"key": key, "label": label, "prompt": prompt, "options": options, **TEAM, **extra}


def purpose(nxt: dict[str, str], holiday_title: str = "Holiday home") -> dict[str, Any]:
    return _q("purpose", "Buying purpose", "What are you primarily looking for?", [
        _o("purpose_holiday", holiday_title, "holiday", nxt["holiday"], "A holiday home in Goa"),
        _o("purpose_permanent", "Permanent residence", "permanent", nxt["permanent"]),
        _o("purpose_investment", "Investment property", "investment", nxt["investment"]),
        _o("purpose_exploring", "Exploring options", "exploring", nxt["exploring"]),
    ], text_next="budget", form_field="purpose")


HOLIDAY_USAGE = _q("holiday_usage", "Holiday-home usage", "How frequently do you plan to use the property?", [
    _o("usage_frequent", "Frequently all year", "frequent", "budget", "Frequently throughout the year"),
    _o("usage_few", "A few times a year", "few_times", "budget"),
    _o("usage_holidays", "Mainly in holidays", "holidays", "budget", "Mainly during holidays"),
    _o("usage_undecided", "Not decided yet", "undecided", "budget"),
], text_next="budget")

INVESTMENT = _q("investment_objective", "Investment objective", "What is your primary investment objective?", [
    _o("inv_rental", "Rental income", "rental_income", "budget"),
    _o("inv_appreciation", "Appreciation", "appreciation", "budget", "Long-term property appreciation"),
    _o("inv_personal", "Personal + rental", "personal_rental", "budget", "Personal use along with rental income"),
    _o("inv_undecided", "Not decided yet", "undecided", "budget"),
], text_next="budget")

GOA_BASED = _q("goa_based", "Based in Goa", "Are you currently based in Goa?", [
    _o("goa_yes", "Yes, based in Goa", "yes", "budget"),
    _o("goa_relocate", "Planning to relocate", "relocating", "budget", "No, but planning to relocate"),
    _o("goa_second", "Second home", "second_home", "budget", "No, considering a second home"),
], text_next="budget")

EXPLORE = _q("explore_choice", "Exploring: next step",
             "Would you prefer to receive the project brochure first or speak with our team?", [
                 _o("explore_brochure", "Share brochure", "brochure", "budget", brochure=True),
                 _o("explore_call", "Arrange a call", "call", "call_time"),
                 _o("explore_later", "I'll get back later", "later", "__end__"),
             ], text_next="budget")


def budget(intro: str, ranges: list[tuple[str, str]]) -> dict[str, Any]:
    opts = [_o(f"budget_{v}", t, v, "timeline") for t, v in ranges]
    opts.append(_o("budget_more_info", "Tell me more first", "more_info", "timeline",
                   "Would like to know more before deciding", brochure=True))
    return _q("budget", "Budget", f"{intro} May we know your approximate budget? Pick one, or type your budget.",
              opts, text_next="timeline", budget_check=True, low_budget_next="low_budget", form_field="budget")


LOW_BUDGET = _q("low_budget", "Still interested (lower budget)",
                "Thanks for sharing. Would you still like to receive the project details and explore the "
                "available options?", [
                    _o("low_share", "Yes, share details", "share_details", "timeline", brochure=True),
                    _o("low_call", "Yes, arrange a call", "call", "call_time"),
                    _o("low_not_now", "Not at the moment", "not_now", "__end__"),
                ], text_next="timeline")

TIMELINE = _q("timeline", "Purchase timeline", "When are you planning to make a purchase?", [
    _o("tl_immediate", "Within 1 month", "immediate", desc="Immediately / within 1 month"),
    _o("tl_3m", "Within 3 months", "3_months"),
    _o("tl_6m", "Within 6 months", "6_months"),
    _o("tl_exploring", "Just exploring", "exploring"),
], form_field="timeline")


def interests(name: str, items: list[tuple[str, str, str | None]]) -> dict[str, Any]:
    return _q("interests", "Property preference", f"What interests you most about {name}?",
              [_o(f"int_{v}", t, v, desc=d) for t, v, d in items])


NEXT_STEP = _q("next_step", "Preferred next step", "How would you like to proceed?", [
    _o("ns_visit", "Site visit", "site_visit", "visit_day", "Schedule a site visit"),
    _o("ns_call", "Call with our team", "call", "call_time", "Arrange a call with the sales team"),
    _o("ns_brochure", "Get the brochure", "brochure", "brochure_followup", "Receive the brochure and project details",
       brochure=True),
], text_next="__handoff__")

VISIT_DAY = _q("visit_day", "Preferred visit date",
               "When would you prefer to visit? Pick one, or type a date (e.g. 14 Dec).", [
                   _o("vd_week", "This week", "this_week"),
                   _o("vd_weekend", "This weekend", "this_weekend"),
                   _o("vd_next", "Next week", "next_week"),
               ])

VISIT_TIME = _q("visit_time", "Preferred visit time", "What time suits you best? Pick one, or type a time.", [
    _o("vt_morning", "Morning", "morning", "__end__", "9 am – 12 pm"),
    _o("vt_afternoon", "Afternoon", "afternoon", "__end__", "12 – 4 pm"),
    _o("vt_evening", "Evening", "evening", "__end__", "4 – 7 pm"),
], text_next="__end__")

CALL_TIME = _q("call_time", "Callback time",
               "What would be a convenient time for our team to call you? Pick one, or type a time.", [
                   _o("ct_morning", "Morning", "morning", "__end__", "9 am – 12 pm"),
                   _o("ct_afternoon", "Afternoon", "afternoon", "__end__", "12 – 4 pm"),
                   _o("ct_evening", "Evening", "evening", "__end__", "4 – 7 pm"),
               ], text_next="__end__")

BROCHURE_FOLLOWUP = _q("brochure_followup", "Sales call after brochure",
                       "Would you also like our sales team to get in touch with you?", [
                           _o("bf_yes", "Yes, please", "yes", "__handoff__"),
                           _o("bf_no", "Not right now", "no", "__end__"),
                       ], text_next="__handoff__")

INTRO = "Great, thank you {name}! 🙏\n\nHere's a quick look at *{property}*:\n{property_details}"
CLOSING = ("Thank you, {name}! 🙏 We've noted your preferences for *{property}*.\n\n"
           "Our team will get in touch with you shortly. You can reply here anytime with a question.\n\n"
           "Reply STOP anytime to end this chat.")


def _rules(matching_budgets: list[str]) -> dict[str, Any]:
    return {
        # HOT: matching budget + buying within 3 months + wants a site visit or call
        "hot": {"timeline_in": ["immediate", "3_months"], "next_step_in": ["site_visit", "call"],
                "budget_in": matching_budgets},
        # WARM: buying within 6 months, or asked for a visit / call; everyone else = Nurture
        "warm": {"timeline_in": ["immediate", "3_months", "6_months"], "next_step_in": ["site_visit", "call"]},
        "budget_below_min_downgrade": False,
    }


TAIL = [NEXT_STEP, VISIT_DAY, VISIT_TIME, CALL_TIME, BROCHURE_FOLLOWUP]

FLOWS: dict[str, dict[str, Any]] = {
    "sauvage_dia_di_reis": {
        "name": "Dia di Reis – Arrosim (Sauvage Homes)",
        "questions": [
            purpose({"holiday": "holiday_usage", "permanent": "budget", "investment": "investment_objective",
                     "exploring": "budget"}),
            HOLIDAY_USAGE, INVESTMENT,
            budget("Dia di Reis villas start at ₹3.85 Cr.",
                   [("₹3.5–4 Cr", "3_5_to_4_cr"), ("₹4–5 Cr", "4_to_5_cr"), ("Above ₹5 Cr", "above_5_cr")]),
            LOW_BUDGET, TIMELINE,
            interests("Dia di Reis", [("3-bedroom villa", "villa", "3-bedroom luxury villa"),
                                      ("Close to the beach", "beach", "Around 4 minutes from the beach"),
                                      ("Portuguese style", "architecture", "Portuguese Revival architecture"),
                                      ("Pool & garden", "pool_garden", "Private pool and garden"),
                                      ("Rental assistance", "management", "Property management and rental assistance"),
                                      ("All of the above", "all", None)]),
            *TAIL,
        ],
        "rules": _rules(["3_5_to_4_cr", "4_to_5_cr", "above_5_cr"]),
    },
    "sauvage_tres_beleza": {
        "name": "Tres Beleza – Camurlim (Sauvage Homes)",
        "questions": [
            purpose({"holiday": "budget", "permanent": "budget", "investment": "investment_objective",
                     "exploring": "budget"}),
            INVESTMENT,
            budget("Tres Beleza starts at ₹7.5 Cr.",
                   [("₹7–8 Cr", "7_to_8_cr"), ("₹8–10 Cr", "8_to_10_cr"), ("Above ₹10 Cr", "above_10_cr")]),
            LOW_BUDGET, TIMELINE,
            _q("configuration", "Configuration", "Which configuration would you prefer?", [
                _o("cfg_3_5", "3.5 BHK", "3_5_bhk"), _o("cfg_4", "4 BHK", "4_bhk"),
                _o("cfg_either", "Open to either", "flexible")], form_field="interest"),
            interests("Tres Beleza", [("Standalone villa", "standalone", "Standalone villa with privacy"),
                                      ("Portuguese style", "architecture", "Portuguese-inspired architecture"),
                                      ("Pool & garden", "pool_garden", "Private pool and garden"),
                                      ("Staff quarters", "staff_quarters", "Separate staff quarters"),
                                      ("Spacious plot", "spacious", "Spacious plot and independent living")]),
            *TAIL,
        ],
        "rules": _rules(["7_to_8_cr", "8_to_10_cr", "above_10_cr"]),
    },
    "sauvage_casa_amigos": {
        "name": "Casa Amigos – Colvale (Sauvage Homes)",
        "questions": [
            purpose({"holiday": "holiday_usage", "permanent": "goa_based", "investment": "investment_objective",
                     "exploring": "explore_choice"}, holiday_title="Holiday estate"),
            HOLIDAY_USAGE, GOA_BASED, INVESTMENT, EXPLORE,
            budget("Casa Amigos is priced at ₹19.5 Cr + taxes.",
                   [("₹18–20 Cr", "18_to_20_cr"), ("₹20–25 Cr", "20_to_25_cr"), ("Above ₹25 Cr", "above_25_cr")]),
            LOW_BUDGET, TIMELINE,
            interests("Casa Amigos", [("4.5 BHK estate", "estate", "Spacious 4.5 BHK estate"),
                                      ("Large private garden", "garden", "Approx. 6,300 sq. ft. private garden"),
                                      ("Swimming pool", "pool", "Private swimming pool"),
                                      ("Portuguese style", "architecture", "Portuguese-inspired architecture"),
                                      ("Total privacy", "privacy", "Privacy and exclusivity"),
                                      ("All of the above", "all", None)]),
            *TAIL,
        ],
        "rules": _rules(["18_to_20_cr", "20_to_25_cr", "above_25_cr"]),
    },
}

PROPERTIES: list[dict[str, Any]] = [
    {"name": "Dia di Reis", "flow": "sauvage_dia_di_reis", "property_type": "villa",
     "location": "Arrosim, South Goa", "price_min": 38_500_000,
     "description": "3-bedroom luxury villas · approx. 2,500 sq. ft. living space · private pool with every villa · "
                    "private garden approx. 700–1,200 sq. ft. · about 4 minutes from the beach · Portuguese Revival "
                    "architecture · gated complex with property management and housekeeping."},
    {"name": "Tres Beleza", "flow": "sauvage_tres_beleza", "property_type": "villa",
     "location": "Camurlim, North Goa", "price_min": 75_000_000,
     "description": "Three standalone Portuguese-inspired villas · 3.5 BHK and 4 BHK · approx. 3,500 sq. ft. plot "
                    "(confirm per configuration) · private pool and garden · separate staff quarters. "
                    "AVAILABILITY: two villas reported available — confirm, then fill 'Availability' to show it."},
    {"name": "Casa Amigos", "flow": "sauvage_casa_amigos", "property_type": "villa",
     "location": "Colvale, North Goa", "price_min": 195_000_000,
     "description": "4.5 BHK Portuguese-inspired luxury estate · ₹19.5 Cr + taxes · approx. 6,450 sq. ft. built-up · "
                    "approx. 6,300 sq. ft. private garden · private pool. POSSESSION: stated as 24 months from ground "
                    "break — confirm the latest timeline, then fill 'Possession' to show it to customers."},
]


def _tpl(name: str, body: str, example: list[str], buttons: list[str] | None = None) -> dict[str, Any]:
    comps: list[dict[str, Any]] = [{"type": "BODY", "text": body, "example": {"body_text": [example]}}]
    if buttons:
        comps.append({"type": "BUTTONS", "buttons": [{"type": "QUICK_REPLY", "text": b} for b in buttons]})
    return {"name": name, "language": "en", "category": "MARKETING", "components": comps}


# WhatsApp templates from the brief ({{1}} = first name, {{2}} = property). Submit with:
#   python -m app.cli whatsapp-templates --submit
# then set WHATSAPP_OPENING_TEMPLATES=sauvage_welcome:en and WHATSAPP_REMINDERS_ENABLED=true.
TEMPLATES: list[dict[str, Any]] = [
    _tpl("sauvage_welcome",
         "Hi {{1}},\n\nThank you for your interest in {{2}} by Sauvage Homes.\n\n"
         "We'd love to help you explore the property and share the relevant details.\n\n"
         "May we ask you a few quick questions to understand your requirements better?",
         ["Rahul", "Dia di Reis"], ["Start", "Speak to our team"]),
    _tpl("lead_reminder_1",
         "Hi {{1}}, just checking if you got a chance to go through the details of {{2}}.\n\n"
         "Would you like us to share more information or help you with any questions?",
         ["Rahul", "Dia di Reis"], ["Share details", "Speak to our team"]),
    _tpl("lead_reminder_2",
         "Hi {{1}}, following up on your enquiry for {{2}}.\n\nAre you still considering a property in Goa? "
         "We'd be happy to assist you with the details, pricing or arrange a call with our team.",
         ["Rahul", "Dia di Reis"], ["Yes, share details", "Arrange a call"]),
    _tpl("lead_reminder_3",
         "Hi {{1}}, we wanted to check if you're still interested in {{2}}.\n\nIf you're planning to explore "
         "the property, we can arrange a site visit or schedule a call at your convenience.",
         ["Rahul", "Dia di Reis"], ["Book a site visit", "Schedule a call"]),
    _tpl("lead_reminder_4",
         "Hi {{1}}, we don't want to keep messaging you unnecessarily.\n\nIf you're still exploring properties "
         "in Goa, feel free to reach out anytime. Our team will be happy to help.",
         ["Rahul"]),
]


def seed_sauvage(db: Session, overwrite: bool = False) -> dict[str, int]:
    """Create (or refresh with overwrite=True) the three properties and their flows. Idempotent."""
    flows_new = flows_updated = props_new = 0
    flows = {f.key: f for f in db.scalars(select(QuestionFlow).where(QuestionFlow.key.in_(FLOWS)))}
    for key, spec in FLOWS.items():
        fl = flows.get(key)
        if fl is None:
            fl = QuestionFlow(key=key, name=spec["name"], intro_message=INTRO, closing_message=CLOSING,
                              questions=spec["questions"], rules=spec["rules"])
            db.add(fl)
            flows[key] = fl
            flows_new += 1
        elif overwrite:
            fl.name, fl.intro_message, fl.closing_message = spec["name"], INTRO, CLOSING
            fl.questions, fl.rules, fl.version = spec["questions"], spec["rules"], fl.version + 1
            flows_updated += 1
    db.flush()
    existing = {p.name: p for p in db.scalars(select(Property))}
    for spec in PROPERTIES:
        p = existing.get(spec["name"])
        if p is None:
            p = Property(**{k: v for k, v in spec.items() if k != "flow"})
            db.add(p)
            props_new += 1
        if p.flow_id is None:
            p.flow_id = flows[spec["flow"]].id
    db.commit()
    return {"flows_created": flows_new, "flows_updated": flows_updated, "properties_created": props_new}
