# Sauvage Homes — WhatsApp qualification flow (Spartex Digital brief)

LeadNest implements the brief with three property-specific flows. This page lists what is ready
and the steps that need the client.

## What is built

| Brief | In LeadNest |
|---|---|
| Separate flow per property | **Dia di Reis**, **Tres Beleza**, **Casa Amigos** — each property is linked to its own flow (Properties → *Question flow*) |
| Property identified from the lead form | The sheet's *Property* column (or the Meta form mapping) picks the property and therefore the flow |
| Welcome with [Start] [Speak to our team] | Template `sauvage_welcome` (see below). "Start" begins the questions; "Speak to our team" hands the chat to sales |
| One question at a time, next depends on the answer | Purpose → holiday usage / investment objective / based in Goa / exploring → budget → timeline → preferences → next step |
| Customers may type their own answer | Every question accepts typing; the customer's words are saved on the lead |
| "Speak to our team" throughout | Shown as the last choice on every question |
| Lower budget is not disqualified | A typed budget below the starting price (e.g. "2.5 crore") asks "Would you still like the details?" |
| Brochure | Sent as a PDF document (Properties → *Brochure (PDF link)*) |
| Site visit → date and time; call → callback time | Buttons (This week / Weekend / Next week; Morning / Afternoon / Evening) or typed (e.g. "14 Dec") |
| Don't ask what the form already answered | Purpose, budget, timeline and configuration are skipped when the lead form already has a matching answer |
| Not interested | "Not interested" stops the automation and marks the lead **Lost** |
| Hot / Warm / Nurture | HOT = matching budget + within 3 months + visit/call · WARM = within 6 months or visit/call · otherwise Nurture |
| Notify and assign sales | Auto-assignment (least busy agent) + follow-up task + **email alert** (needs SMTP, below) |
| Reminders 2–3 h / 24 h / 48–72 h / 5–7 days | Only to customers who never replied; stop on reply, STOP, "not interested" or takeover |
| Lead status Follow-up / Closed | Added (*Follow-up*, *Closed (won)*) |
| Admin-editable price, availability, possession | Properties page; unconfirmed facts are not shown to customers until filled in |

Assumptions where the brief is ambiguous (change them in **Forms & flows**):
- Dia di Reis and Tres Beleza follow their own sections; Casa Amigos uses the general conditional questions (section 4).
- Casa Amigos possession and Tres Beleza availability are kept in the CRM description only, until sales confirms them.
- "What interests you most" is a single choice (WhatsApp lists allow one), with "All of the above".

## Setting it up

1. **Properties and flows** (already done on the demo server):
   ```bash
   lnc exec app python -m app.cli seed-sauvage
   ```
2. **Brochures:** Properties → each property → *Brochure (PDF link)*: a public `https://…pdf` link.
3. **Confirmed facts:** fill *Possession* (Casa Amigos) and *Availability* (Tres Beleza) once sales confirms.
4. **Sales team:** Settings → Users: add each salesperson (role *agent*) with their real email.
5. **WhatsApp number:** the client's own WhatsApp Business number, business verification and a payment
   method in Meta (the test number can only message 5 numbers, and templates are not approved without these).
6. **Templates** (welcome + 4 reminders, wording from the brief) — submit for Meta approval:
   ```bash
   lnc exec app python -m app.cli whatsapp-templates            # preview
   lnc exec app python -m app.cli whatsapp-templates --submit   # submit to Meta
   ```
7. **Settings** in `.env.production`, then `lnc up -d`:
   ```ini
   WHATSAPP_OPENING_TEMPLATES=sauvage_welcome:en
   WHATSAPP_ALLOW_GENERIC_OPENING=false
   WHATSAPP_REMINDERS_ENABLED=true          # once the 4 reminder templates are approved
   PUBLIC_URL=https://your-crm-address
   SMTP_HOST=smtp.gmail.com                 # sales alert emails
   SMTP_PORT=587
   SMTP_USER=alerts@yourdomain.com
   SMTP_PASSWORD=app-password
   SMTP_FROM=alerts@yourdomain.com
   SALES_ALERT_EMAILS=sales@yourdomain.com  # always copied, besides the assigned salesperson
   ```

Everything new is off or unchanged until it is configured: existing properties keep their flows,
reminders and email alerts stay off, and other clients' installs are not affected.
