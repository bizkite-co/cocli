# SMS Messaging Policy

**Status:** BizKite's A2P 10DLC campaign was submitted on 2026-12-11. The
read-only API check on 2026-12-13 returned `IN_PROGRESS` (still in review). The
public SMS consent form and CoCli consent recording workflow are deployed. This
document records the choices and copy prepared for submission so another CoCli
campaign can reproduce the setup. If any field was edited in Twilio Console
before submission, replace the corresponding text here with the saved value.

## Purpose and scope

BizKite uses its Twilio number to receive customer SMS inquiries. Inbound
messages may be forwarded to the BizKite operator for review. The only response
before web-form opt-in may be an automated acknowledgement that provides the
public consent-form link. BizKite may send customer-care replies about the
inquiry only after the sender has explicitly opted in through the published
web form and that opt-in has been recorded. No marketing, promotional, or
unrelated messages are permitted under this campaign.

This policy applies to SMS sent through Twilio and to any CoCli command,
interface, webhook, or automation that sends SMS on BizKite's behalf. Internal
notifications to the BizKite operator must be documented separately in the
Twilio campaign description and message samples if Twilio sends them by SMS.

## Consent requirements

The public form must:

- Ask for the person's mobile phone number.
- Present a separate, unchecked checkbox for SMS consent; submitting the form
  without checking it must not grant consent.
- Identify the registered Brand name, BizKite LLC, and say that consent covers
  replies about the person's customer-care inquiry.
- Disclose that message frequency varies and that message and data rates may
  apply.
- Explain that consent is not a condition of purchase, where applicable.
- Link to the public Privacy Policy and Terms & Conditions.
- Explain how to get help and how to stop messages (HELP and STOP).
- Record the form submission and the exact consent language/version shown.

No customer-care reply may be sent until the opt-in is recorded. A person may
withdraw consent at any time, including by replying STOP. An opt-out
immediately blocks further customer-directed SMS, except a single confirmation
required to acknowledge the opt-out. A later opt-in must be explicit and
recorded as a new event.

When CoCli syncs inbound messages, standard opt-out keywords and clear
requests to stop must append an `opt_out` event and change the current index
row to `opted_out`. Twilio's own opt-out handling remains active as an
additional carrier-side block.

## Consent evidence CoCli must retain

Consent is an auditable event, not a free-form note or a single mutable boolean.
Store one JSON object per event under the campaign-specific Twilio prefix:

```text
twilio/{campaign}/consent/events/{event_id}.json
twilio/{campaign}/consent/index.usv
```

The local mirror should use the same relative path under CoCli's data home. The
S3 bucket must remain private; the public web form must submit through a
server-side endpoint with narrowly scoped permission to write this prefix.
Never put AWS credentials in the website's browser code.

`event_id` is a unique opaque identifier for one event (for example, a UUID),
not the phone number. Keep the event files append-only so a later opt-out or
re-opt-in does not erase the prior history. `index.usv` is the lookup index,
with one current row per normalized phone number and campaign. It should
contain the current consent status, message purpose, timestamp, and the event
ID that established that status. CoCli must look up the recipient's normalized
phone number in this index immediately before a customer-care send and allow
the send only when the current status is opted in for that purpose. An opt-out
must update the current index state immediately. The event files remain the
audit source; the index is a rebuildable materialized view and must be updated
through a single-writer or equivalent concurrency-safe path.

The USV index columns are `phone_e164`, `status`, `purpose`,
`updated_at_utc`, and `event_id`. Keep `phone_e164` in the private bucket so
CoCli can perform a direct exact lookup; do not put phone numbers in object
keys.

Before CoCli is used to authorize customer-directed SMS, each consent event
must retain at least:

- The normalized phone number and the person/contact record, when known.
- Event ID and type: opt-in, opt-out, or consent correction.
- Event timestamp in UTC and the server receipt timestamp.
- Collection source and public form URL.
- The exact disclosure text or immutable disclosure version shown to the user.
- The campaign/purpose covered by the consent.
- Submission identifier and any available evidence needed to verify it.
- For opt-outs, the received STOP message and timestamp; for re-consent, a link
  to the new opt-in event.

CoCli's `calling consent-check` command reads the S3 index and reports whether a
number is currently opted in for customer-care replies. `calling send-reply`
uses the same S3-backed check immediately before sending and refuses to send if
the index is missing, unavailable, or does not show an active opt-in for that
purpose. The web intake and index writer are deployed for BizKite's `handex`
campaign. Do not send a customer-care reply until the form opt-in is recorded.
An inbound acknowledgement that links to the form is allowed by policy but is
not active unless the Twilio inbound webhook is configured to send it. The
general-purpose `test-sms` command is for controlled tests to an authorized
number, never as a customer reply mechanism.

## BizKite A2P 10DLC campaign record

These are the choices and text used for the submitted BizKite campaign. For a
different CoCli user, replace the Brand name, form URL, policies, campaign
purpose, storage campaign, and sample content. Keep the submitted values in
Twilio Console as the authoritative record if the campaign is later edited.

The CoCli campaign slug is `handex`; consent records are stored under
`s3://cocli-data-handex/twilio/handex/consent/`. Other campaigns use their own
configured data bucket and `twilio/{campaign}/consent/` prefix.

Check the live A2P status from the repository with
`uv run python scripts/check_twilio_a2p_status.py --campaign handex`. The
read-only script uses CoCli's existing Twilio config resolver and `op-hello`
for any `op://` credential references; it does not print or persist secrets.
For another campaign, substitute its configured CoCli campaign name. The script
matches the configured Twilio sender to its Messaging Service before reporting
the campaign state.

| Twilio field | Submitted choice |
| --- | --- |
| Use case | Customer Care |
| Primary opt-in method | Web form |
| Proof URL | <https://bizkite.net/sms-consent/> |
| Privacy Policy URL | <https://bizkite.net/privacy-policy/> |
| Terms & Conditions URL | <https://bizkite.net/terms-conditions/> |
| Embedded links in sample messages | No |
| Phone numbers in sample messages | No |
| Text keyword opt-in | Not supported as the campaign's signup method; leave opt-in keyword and opt-in message fields blank. Twilio applies its default `START`, `YES`, and `UNSTOP` keywords when the fields are blank. |

### Campaign description

> BizKite LLC uses this campaign for one-to-one customer-care replies to people
> who submit the BizKite SMS consent form about an inquiry they initiated.
> Incoming SMS inquiries are reviewed by the BizKite operator. The operator
> replies by SMS only after the sender has explicitly opted in through the
> form. Messages are limited to that inquiry; no marketing or unsolicited
> messages are sent.

### Message flow

> People who want a text reply about an inquiry visit
> https://bizkite.net/sms-consent/, enter their U.S. mobile number, review the
> SMS disclosures and linked Privacy Policy and Terms & Conditions, and check
> the separate, unchecked consent box. On successful submission, the form
> records the phone number, consent text and version, timestamp, and event ID
> in private CoCli campaign storage and displays an on-page confirmation. The
> BizKite operator sends a customer-care reply only after CoCli's consent index
> shows the number opted in for customer-care replies. Messages are limited to
> the inquiry; no marketing or unrelated texts are sent. Recipients can reply
> STOP to opt out or HELP for help.

The live form does not send an SMS confirmation when someone submits it. Do not
describe an SMS confirmation or an automatic inbound SMS acknowledgement as
active unless the Twilio webhook and its response behavior have been configured
and verified. CoCli's send command remains blocked until the consent event is
stored and the S3 index reports `opted_in` for `customer-care-replies`.

The form's unchecked consent box displays this exact language:

> I agree to receive SMS replies from BizKite LLC about my customer-care
> inquiry. Message frequency varies. Message and data rates may apply. Reply
> STOP to opt out or HELP for help. Consent is not a condition of purchase.

After a successful submission, the page displays:

> Your consent has been recorded. BizKite LLC may now text you customer-care
> replies about your inquiry. Message frequency varies; message and data rates
> may apply. Reply STOP to opt out or HELP for help.

### Sample messages

These are the three samples provided in the registration. Bracketed text is
variable content.

1. `BizKite LLC: Thanks for your message about [topic]. I received your question and will follow up here. Reply STOP to opt out.`
2. `BizKite LLC: To help with your question about [topic], could you send [requested detail]? You can reply here with the information.`
3. `BizKite LLC: Regarding your question about [topic], [answer or next step]. Reply here if you need more help.`

Twilio's current A2P quickstart recommends indicating an opt-out mechanism in
each sample message. The submitted examples include it in sample 1; if revising
or reusing these samples, add `Reply STOP to opt out.` to each one when that
matches the actual messages and current Twilio form guidance.

### Reusable CoCli campaign template

For a CoCli operator using web-form consent, the repeatable registration
pattern is:

1. Select the Customer Care use case and Web form as the primary opt-in method.
2. Publish the consent form and linked Privacy Policy and Terms & Conditions
   before submitting the Campaign.
3. Link the form submission to the campaign-specific consent event store and
   `consent/index.usv`; require an active purpose-matched index row before a
   customer-directed SMS send.
4. Describe only the consent and message behavior that is live. Distinguish an
   on-page form confirmation from an SMS confirmation or inbound webhook
   acknowledgement.
5. If signup by keyword is not supported, leave both keyword fields blank.
   Twilio may show its standard `START`, `YES`, and `UNSTOP` defaults in the
   campaign details; do not describe those as the web form's opt-in path.
6. Provide at least two realistic samples with the registered Brand name and
   bracketed variable content. Declare links and phone numbers only if they
   appear in the actual sample traffic.

Twilio's guidance says recurring campaigns need an immediate SMS opt-in
confirmation even when consent was collected by web form. Reassess this if a
CoCli campaign changes from one-to-one customer-care replies to recurring
messages. Do not claim that such a confirmation is implemented until the SMS
response is configured and verified.

### Twilio references

- [Direct Sole Proprietor Campaign registration](https://www.twilio.com/docs/messaging/compliance/a2p-10dlc/direct-sole-proprietor-registration-overview-new%20experience)
- [A2P 10DLC registration quickstart](https://www.twilio.com/docs/messaging/compliance/a2p-10dlc/quickstart)

## Public policy pages

- Privacy Policy: <https://bizkite.net/privacy-policy/>
- Terms & Conditions: <https://bizkite.net/terms-conditions/>

The public pages must remain consistent with the live form and this policy.
Update both if the Brand name, consent language, messaging purpose, frequency,
or opt-out process changes.
