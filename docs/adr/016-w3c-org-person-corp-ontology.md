# ADR-016: W3C ORG, Schema.org, and vCard Person-Corp Relational Ontology

**Status:** Accepted (2026-11-23)

**Task:** `adr-json-schema-formalize-w3c-org-schema.org-person-corp-ontology-organizational-units-and-contactpoint-signature-fields-update-agents.md-llm-docs`

**Extends:** [ADR-014: Org, branch, and person relationships](014-org-branch-person-relationships.md)

## Context

In ADR-014, we introduced the retained `RELATIONSHIP_JOURNAL` (`wal/relationships/{period}_{writer}.usv`) and its closed predicate vocabulary (`parentOrganization`, `department`, `hasSite`, `worksFor`, `membership`, `usesEmailService`, `usesTechnology`).

When ingesting real-world B2B email signatures and organizing corporate headquarters versus internal departments (such as Higginbotham's IT department in Fort Worth), two modeling ambiguities surfaced:

1. **Organizational Unit vs. Job Role:**
   - When adding IT personnel (`ty-lane`, `kenny-melton`, `sean-barczynski`) to `companies/higginbotham`, `"IT"` was initially placed in `Person.role`.
   - When we obtained Kenny Melton's email signature:
     ```text
     Kenny Melton  |  Director of Data and Development
     p 817-349-2202  | c 817-360-0327  | e KMelton@higginbotham.com
     ```
     it became clear that **`IT`** is an **Organizational Unit** (`org:OrganizationalUnit` / `schema:department`), whereas **`Director of Data and Development`** is the person's **Role / Job Title** (`org:Role` / `schema:jobTitle`) within that unit.
2. **Typed Contact Channels & Aliases (`ContactPoint` / vCard):**
   - A single `Person.phone` and `Person.email` field loses critical multi-channel B2B outreach data from signatures:
     - `p 817-349-2202` is a direct work line (`TEL;TYPE=work,voice`), tied to the person's employment post (**person-corp**).
     - `c 817-360-0327` is a mobile/cell phone (`TEL;TYPE=cell,voice`), tied to the sovereign `Person`.
     - `e KMelton@higginbotham.com` is the primary email address, while `KMelton@higginbotham.net` is an active secondary alias (`alternate_emails`).
3. **Relational Database Projection ("Person-Corp"):**
   - For DuckDB queries and the ADR-015 Postgres catalog interface, we need a clear relational mapping of how `Company`, `Person`, and the **person-corp** associative entity (`RELATIONSHIP_JOURNAL`) join together, backed by a machine-validated JSON Schema (`docs/_schema/ontology/org-person-corp.schema.json`).

## Decision

### 1. Ground the Ontology in Three Published Standards

Rather than inventing proprietary terminology, `cocli` adopts the intersection of three published specifications:

| Standard | Specification URI | Role in `cocli` |
| :--- | :--- | :--- |
| **W3C Organization Ontology (ORG)** | `https://www.w3.org/TR/vocab-org/` | Defines `org:FormalOrganization` (legal entity / HQ), `org:OrganizationalUnit` (branch or functional department), `org:Membership` (the n-ary **person-corp** join record), `org:Role`, and `org:Site`. |
| **Schema.org** | `https://schema.org/` | Defines `parentOrganization`, `subOrganization`, `department`, `worksFor`, `jobTitle`, `PostalAddress`, and `ContactPoint`. |
| **IETF vCard (RFC 6350 / RFC 7095)** | `https://www.rfc-editor.org/rfc/rfc6350` | Defines contact channel types: `work` (`work_phone`), `cell` (`mobile_phone`), `main` (company switchboard), and primary `email` vs `alternate_emails`. |

### 2. Organization Classification (`Company.org_class`)

Every sovereign `Company` record (`companies/<slug>/_index.md`) represents an `org:Organization` and may declare an optional `org_class`:

- **`formalOrganization`** (`org:FormalOrganization`): A legally recognized business entity or corporate headquarters (e.g., `companies/higginbotham`). When a `formalOrganization` has child branches or departments (`companies/<slug>/units/` symlinks or `hq` tag), the TUI designates it with a bold cyan `(HQ)` indicator.
- **`organizationalUnit`** (`org:OrganizationalUnit`): A regional branch office or division that has its own identity, address, phone, or staff (e.g., `companies/higginbotham-insurance-financial-services-cleburne`), linked to its parent via a `parentOrganization` fact in `wal/relationships/`.
- **`department`** (`schema:department` / `org:OrganizationalUnit`): A functional department within an organization (e.g., `IT`, `Data and Development`).
  - A department with its own distinct facility, switchboard, or sub-hierarchy may be materialized as a sovereign `Company` record with `org_class: department` and linked via a `department` fact in `wal/relationships/`.
  - Regardless of whether the department is materialized as its own company folder, a `Person` working in that department carries `department: "IT"` on their `Person` record while their `Person.role` stores their actual job title (`"Director of Data and Development"`).

### 3. Typed Contact Points & Email Aliases on `Person`

To preserve all channels discovered in email signatures and OSINT without breaking existing callers that read `Person.phone` and `Person.email`:

- **`role: Optional[str]`** (`schema:jobTitle` / `org:Role`): The person's formal job title or functional role (e.g., `"Director of Data and Development"`).
- **`department: Optional[str]`** (`schema:department` / `org:OrganizationalUnit`): The organizational unit or department name (e.g., `"IT"`).
- **`phone: OptionalPhone`**: The primary dialable phone number used by default when pressing `p` in the TUI.
- **`work_phone: OptionalPhone`** (`vCard TEL;TYPE=work,voice`): Direct office/desk phone (`p` / `o` / `d` in email signatures).
- **`mobile_phone: OptionalPhone`** (`vCard TEL;TYPE=cell,voice`): Mobile/cell phone (`c` / `m` in email signatures).
- **`email: Optional[EmailAddress]`** (`vCard EMAIL;TYPE=work,pref`): Primary canonical email address (`e` in email signatures).
- **`alternate_emails: list[EmailAddress]`**: Secondary/alias email addresses for the same person (e.g., `["KMelton@higginbotham.net"]` when `email` is updated to `KMelton@higginbotham.com`). `Person.save()` syncs both `email` and `alternate_emails` into the campaign `EmailIndexManager`.

### 4. The "Person-Corp" Relational Schema

In relational terms (DuckDB and ADR-015), `RELATIONSHIP_JOURNAL` (`wal/relationships/{period}_{writer}.usv`) folded by `fold_relationship_instances` is the **person-corp** (`org:Membership`) associative table:

- **`companies` relation**: Sovereign `Company` records (`slug` PK, `org_class`, `domain`, `phone_number`, `street_address`, `city`, `state`, `zip_code`).
- **`people` relation**: Sovereign `Person` records (`slug` PK, `name`, `role`, `department`, `email`, `alternate_emails`, `phone`, `work_phone`, `mobile_phone`).
- **`relationships` (`person_corp`) relation**: Folded `RelationshipRecord` rows (`relationship_id` PK, `subject_type`, `subject`, `predicate`, `object_type`, `object_key`, `started_at`, `ended_at`, `is_primary`, `source`, `method`, `observed_at`).
  - `person -> worksFor -> company` and `person -> membership -> company` join `people.slug = relationships.subject` to `companies.slug = relationships.object_key`.
  - `company -> parentOrganization -> company` and `company -> department -> company` join child units/departments to their parent organization.

### 5. Canonical JSON Schema

The formal ontology is published as a Draft 2020-12 JSON Schema at `docs/_schema/ontology/org-person-corp.schema.json`. It defines the JSON/YAML structure and semantic URI mappings (`x-jsonld-type`, `x-jsonld-predicate`, `x-vcard-type`) for:
- `Organization` (`Company`)
- `Person`
- `ContactPoint`
- `RelationshipRecord` (`PersonCorpMembership`)

## Consequences

- **No More Overloading `role` with Department Names:** `Person.department` holds `"IT"`, while `Person.role` holds `"Director of Data and Development"`.
- **Full Signature Fidelity:** Work desk lines (`p`), cell lines (`c`), and secondary domain aliases (`.net` vs `.com`) round-trip through `Person.save()`, the entity field WAL (`cocli/core/wal.py`), `PersonDetail`, and `EditContactModal`.
- **No `<Company> - <Person>` Pseudo-Companies:** Agents and scripts must never create a `Company` record per employee; employees are always sovereign `Person` records linked via `worksFor` in `wal/relationships/`.
