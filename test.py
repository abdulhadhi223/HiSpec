Acoustic Intelligence (ACINT)

NMDB feature design
Draft for review, 29 December 2026

Introduction and objective

Give authorized NMDB users one place to retrieve an acoustic event, its original XML, the recording and the report supplied with it. An event must remain usable even if NMDB never receives a separate platform file.

Feature definition

A MOSAIC operator exports analysis folders as UTF-8 XML and associated files to a chosen directory. ACINT starts when those files reach NMDB. It validates the submission, stores the originals and makes the resulting record available through the NMDB API.

|Input        |Availability        |How NMDB uses it                                                                                                         |
|-------------|--------------------|-------------------------------------------------------------------------------------------------------------------------|
|Acoustic XML |Confirmed input     |Create the event from `AnalysisFolder`. Preserve the source, comments, ownship, track, signal time and reported identity.|
|WAV recording|Expected input      |Store the original recording. Read its sample rate and channel count from the WAV header.                                |
|Report       |In epic scope       |Link the supplied report to its event. The epic gives ODT and DOCX as examples.                                          |
|Platform XML |Delivery unconfirmed|Process `PlatformFolder` independently if supplied. Preserve its contents and document references.                       |

MOSAIC Analog Audio Input, §5.3.1, describes recording a WAV at 44,100 Hz. It leaves the transfer to NMDB unspecified. Treat that rate as a reference until the file acceptance rules are confirmed.

In scope

• Generate sample XML and provide an import service for acoustic data, WAV files and reports. Include a separate import path for platform XML.
• Provide create, read, update and delete operations, controlled downloads, error reporting, audit logs and automated tests.
• Map routes in Kong and coordinate the permission matrix and Active Directory permissions with the Enterprise team.

Out of scope

Live audio capture, signal analysis, automatic platform matching, edits to NRD, export back to MOSAIC and new user interface screens are outside this design.

Source basis — ACINT epic, General Info and Scope. MOSAIC Acoustic Data Export, §§1.2 and 3.1–3.3. MOSAIC Platform Data, §§1.2 and 3.3.4–3.3.5.

Functional requirements

The ACINT epic covers acoustic imports and record management. R08 extends the design to cover platform data if it becomes available.

|ID |Area                |Required behavior                                                                                                                                                  |
|---|--------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------|
|R01|Import              |Accept acoustic XML through an ingestion endpoint. Associate each supplied WAV and report with the intended event.                                                 |
|R02|Validation          |Validate XML against the agreed XSD. Check file contents, file roles and required attachments. Report errors against the affected file or element.                 |
|R03|Storage             |Keep each original file and its metadata together under one record ID. Preserve the difference between a missing value and zero.                                   |
|R04|Record access       |Create records through import. Support list, detail, file retrieval, update and delete operations for authorized users.                                            |
|R05|Recovery and logging|Record the caller, time, request ID and outcome. Prevent partial records and duplicate records when an import is retried.                                          |
|R06|Permissions         |Update the permission matrix, arrange the AD permissions with Enterprise and map every route in Kong. Check authorization on each operation and each file request. |
|R07|Test data           |Generate repeatable sample XML and run automated tests for valid inputs, rejected submissions, recovery and permissions.                                           |
|R08|Platform import     |Accept platform XML separately. Retain repeated items, local references and the owner of each linked document. Never require this file to create an acoustic event.|

Proposed record operations

• Create. Authorize the import before staging files. Return a record ID once the files are saved and the database transaction has committed.
• Read. List accessible records and open a record by ID. Check download permission on the parent record before returning a file.
• Update. Allow edits to NMDB notes. Keep imported values and original files unchanged until a source correction policy is agreed.
• Delete. Hide the record and block further downloads. Retain the audit history and defer physical removal to the approved retention policy.

Design decisions

The proposed design keeps the delivery method separate from validation and storage.

|Decision        |Proposal and rationale                                                                                                                                                                                          |
|----------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
|Service boundary|Use an ACINT module in the NMDB FastAPI service. Give each XML type its own validator and share file storage, authorization and logging. This allows either import to run independently.                        |
|File grouping   |Submit one XML file per request. Use named multipart fields for the acoustic XML, WAV and report. The acoustic sample gives no file key. Never infer a match from similar names or times.                       |
|Database        |Create a dedicated PostgreSQL schema named `acint` in NMDB. Manage its tables with SQLAlchemy and Alembic. With no foreign keys to NRD or mission tables, it can also run in a separate database.               |
|File storage    |Use a private, persistent volume shared by the service replicas. Store a generated relative key, original name, size, checksum and role in PostgreSQL. This keeps the files available across container restarts.|
|Validation      |Validate each XML type with its approved local XSD and dependencies. Use full XML paths to distinguish ownship and track fields with identical names. Reject ambiguous file references.                         |
|Retry behavior  |Reserve a unique retry key per caller and import type. Compare the XML, file roles, names and checksums. An identical replay returns the existing ID. Reuse with different content returns a conflict.          |

Questions to resolve before implementation

• Delivery. How will files reach NMDB? If the operator exports several folders, how will the sender group each event with its files?
• File rules. Are WAV and report files mandatory, optional or delivered later? Confirm allowed report formats, file counts and size limits.
• Platform feed. Will NMDB receive platform XML? The platform specification describes importing data into MOSAIC.
• Schema versions. Obtain the production XSDs, including types.xsd, and sample packages. Resolve differences such as mbFolderName_63 in the field list and mbName_63 in the platform schema.
• Operations. Confirm database placement, storage capacity, retention, correction rules and which AD groups may use each operation.

Import workflow

Kong routes the request to NMDB. After authorization, the service chooses one branch from the XML root. Each submission succeeds or fails independently.

flowchart TD
    entry["Receive an authorized import, stage files and check the retry key"]
    ae["Validate AnalysisFolder XML and check any WAV and report"]
    pf["Validate PlatformFolder XML and resolve document references"]
    validate{"All checks passed?"}
    reject["Reject the import and list the errors"]
    files["Save original files and verify stored copies"]
    commit["Commit metadata and file links"]
    recover["Check commit status before cleanup or retry"]
    done["Return the record ID"]

    entry -->|Acoustic event| ae
    entry -->|Optional platform import| pf
    ae --> validate
    pf --> validate
    validate -->|No| reject
    validate -->|Yes| files
    files --> commit
    commit --> done
    files -.->|Write failure| recover
    commit -.->|Write failure| recover

Figure 1. Proposed import workflow for one new submission.

How NMDB handles exceptions

• Validation fails. Return the affected filename or XML path and the reason. Remove staged files and keep the failed attempt in the log. No record is visible.
• A write is interrupted. Check the request ID for a committed record. Remove only files confirmed to have no owner. If the outcome is unknown, retain the files until the service can verify the result.
• A request is repeated. Return the original result for a completed retry. If the first request is still running, report it as in progress and skip a second write.

Logical database schema

Each successful import creates one record in the proposed acint schema. A record represents exactly one acoustic event or one platform folder, never both.

erDiagram
    import_attempt }|--o| record : "refers to"
    record ||--|{ stored_file : owns
    record ||--o| acoustic_event : represents
    record ||--o| platform_folder : represents
    stored_file ||--o{ document_ref : "is referenced by"
    platform_folder ||--o{ platform_identity : contains
    platform_folder ||--o{ platform_instance : contains
    platform_folder ||--o{ platform_component : contains

Figure 2. Proposed ACINT tables and relationships.

The symbols at each end show how many rows may relate to one row at the other end. A circle means zero is allowed, a bar means one, and a crow’s foot means many. Each record has exactly one of the two possible types, acoustic_event or platform_folder.

Relationship rules

• Import history. Failed attempts may have no record. A successful import and its retries point to one record, which owns the XML and all supplied files.
• Acoustic identity. Preserve the identity as reported. A name match with a later platform import cannot change that snapshot or establish a link.
• Platform contents. Keep repeated identities, instances and components in source order. Resolve localID references only within their own folder.
• Document ownership. Each Document reference links a file to its folder, instance or component using the exact XML path and element position. Two owners can reference the same stored file.
• Filename example. Two imports can each contain report.docx under different storage keys. Each mbFileName_255 must resolve to one file in its own submission.

Acceptance criteria

Run each check with generated samples. The last column links each test to its requirements.

|ID  |Test condition                                                                   |Expected result                                                                                                                                                      |Requirements|
|----|---------------------------------------------------------------------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------|------------|
|AC01|Import valid acoustic XML, a WAV and a report without platform XML.              |One event is available by ID. All three downloads match the original checksums. Repeat with ODT and DOCX reports. No platform row is required.                       |R01, R03    |
|AC02|Supply different ownship and track positions, a zero and an empty optional value.|Each position stays under its own XML path. Zero remains zero. The empty value is not converted to zero. The original XML is retrievable.                            |R02, R03    |
|AC03|Submit malformed XML, a wrong root or a renamed non-WAV file.                    |Each case returns a specific reason and request ID. No event or downloadable file appears. The failed attempt is logged.                                             |R02, R05    |
|AC04|Omit an attachment under both required and optional rules.                       |If required, the service names the missing file role and rejects the import. If optional, the import succeeds without a placeholder.                                 |R01, R02    |
|AC05|Repeat or interrupt an import.                                                   |An identical retry returns the same ID. Changed content under the same key causes a conflict. A failed write leaves no partial record.                               |R03, R05    |
|AC06|Read, edit and delete an event.                                                  |List and detail agree. A notes edit preserves the original. After deletion, list, detail and direct downloads no longer expose the record. The audit history remains.|R04, R05    |
|AC07|Call every mapped route with and without the required permission.                |Kong routes match the AD permission matrix. Authorized calls succeed. Denied calls cannot read files or change data, even with a known ID.                           |R04, R06    |
|AC08|Generate the same sample set twice.                                              |The same seed produces equivalent XML and expected results. Automated tests cover both successful and failed imports.                                                |R07         |
|AC09|Import a platform folder containing repeated items and two owners of a file.     |Both owners and all repeated items are retained. One file resolves both references. Existing acoustic events remain unchanged.                                       |R08         |
|AC10|Supply a missing or ambiguous platform document reference.                       |The service reports the unresolved reference and creates no folder. It never selects a file from another import.                                                     |R02, R08    |




# ACINT diagrams

**NMDB feature design**
Draft for review, 29 December 2026

## Import workflow

Kong routes the request to NMDB\. After authorization, the service chooses one branch from the XML root\. Each submission succeeds or fails independently\.

```mermaid
flowchart TD
    entry["Receive an authorized import, stage files and check the retry key"]
    ae["Validate AnalysisFolder XML and check any WAV and report"]
    pf["Validate PlatformFolder XML and resolve document references"]
    validate{"All checks passed?"}
    reject["Reject the import and list the errors"]
    files["Save original files and verify stored copies"]
    commit["Commit metadata and file links"]
    recover["Check commit status before cleanup or retry"]
    done["Return the record ID"]

    entry -->|Acoustic event| ae
    entry -->|Optional platform import| pf
    ae --> validate
    pf --> validate
    validate -->|No| reject
    validate -->|Yes| files
    files --> commit
    commit --> done
    files -.->|Write failure| recover
    commit -.->|Write failure| recover
```

*Figure 1\. Proposed import workflow for one new submission\.*

### How NMDB handles exceptions

- **Validation fails\.** Return the affected filename or XML path and the reason\. Remove staged files and keep the failed attempt in the log\. No record is visible\.
- **A write is interrupted\.** Check the request ID for a committed record\. Remove only files confirmed to have no owner\. If the outcome is unknown, retain the files until the service can verify the result\.
- **A request is repeated\.** Return the original result for a completed retry\. If the first request is still running, report it as in progress and skip a second write\.

## Logical database schema

Each successful import creates one record in the proposed `acint` schema\. A record represents exactly one acoustic event or one platform folder, never both\.

```mermaid
erDiagram
    import_attempt }|--o| record : "refers to"
    record ||--|{ stored_file : owns
    record ||--o| acoustic_event : represents
    record ||--o| platform_folder : represents
    stored_file ||--o{ document_ref : "is referenced by"
    platform_folder ||--o{ platform_identity : contains
    platform_folder ||--o{ platform_instance : contains
    platform_folder ||--o{ platform_component : contains
```

*Figure 2\. Proposed ACINT tables and relationships\.*

The symbols at each end show how many rows may relate to one row at the other end\. A circle means zero is allowed, a bar means one, and a crow’s foot means many\. Each record has exactly one of the two possible types, `acoustic_event` or `platform_folder`\.

### Relationship rules

- **Import history\.** Failed attempts may have no record\. A successful import and its retries point to one record, which owns the XML and all supplied files\.
- **Acoustic identity\.** Preserve the identity as reported\. A name match with a later platform import cannot change that snapshot or establish a link\.
- **Platform contents\.** Keep repeated identities, instances and components in source order\. Resolve `localID` references only within their own folder\.
- **Document ownership\.** Each `Document` reference links a file to its folder, instance or component using the exact XML path and element position\. Two owners can reference the same stored file\.
- **Filename example\.** Two imports can each contain `report.docx` under different storage keys\. Each `mbFileName_255` must resolve to one file in its own submission\.
