# NRD Update Nominations – QA Closeout

## 1. Introduction

QA exercised all **19 API operations** documented for NMDB feature F002. The **major issue** is that the draft owner could not reassign a proposal to another user in any tested case.

QA also encountered errors when proposing changes to different columns of the same row, both during proposal creation and when adding a cell edit to an existing draft. The creation request also raised concerns about how the API identifies the creator and validates a proposed new row.

## 2. Feature Summary

The Launch Portal lets users propose changes to NRD reference data. NMDB stores the proposed changes separately from the master data. The `entity_type` identifies the NRD table. For an existing row, `entity_id` is its unique object ID.

| Change type | Meaning |
| --- | --- |
| `EDIT` | Propose a new value for one column of an existing row. The `field_name` identifies the column and `proposed_value` holds the new value. |
| `ADD_RELATION` | Propose a new row. The `relation_data` object contains column names and values. The new row has no existing `entity_id` or single `field_name`. |
| `REMOVE_RELATION` | Propose removing an existing row. The `entity_id` identifies the row and `relation_data` contains a snapshot of it. |

A draft can contain multiple cell edits across rows. Submission requires at least one active edit and makes the edits read-only. A reviewer approves or rejects the entire proposal. Rejection releases the locks. Approved proposals retain their locks through nomination until successful export.

## 3. Feature Scope

### In scope

- Proposal creation, retrieval, filtering and deletion, including ownership and entity locks.
- Cell edits, submission, approval, rejection, dirty flag handling and reassignment.
- Export batch creation, listing, retrieval and export, including the API requests and responses.

### Out of scope

Launch Portal screens, the external system’s processing of exported data and changes to the master extract fall outside this review. The API tables list the intended permissions. Separate access-control and database test results were not supplied.

## 4. APIs Tested

The tables show expected behavior, permissions and roles from the F002 design. They preserve the design’s abbreviated paths. The findings in sections 4.1–4.5 use the full paths shown in Swagger.

### Proposals

| Method | Endpoint | Description | Permission | Role | Comments |
| --- | --- | --- | --- | --- | --- |
| `POST` | `/nrd-updates/proposals` | Create a draft with initial edits. | `Perm_NRDUpdateProposal_Create` | Analyst, `NMDB_Manager` | Same-row edits (4.1), creator identity (4.4) and new-row data (4.5). |
| `GET` | `/nrd-updates/proposals` | List and filter proposals. | `Perm_NRDUpdateProposal_Read` | Analyst, `NMDB_Manager` | Covers all entity types. |
| `GET` | `/nrd-updates/proposals/{proposalId}` | Get proposal details. | `Perm_NRDUpdateProposal_Read` | Analyst, `NMDB_Manager` | Includes status, owner and summary. |
| `GET` | `/nrd-updates/proposals/approved` | List approved proposals. | `Perm_NRDUpdateProposal_Read` | Analyst, `NMDB_Manager` | Eligible for nomination to a batch. |
| `DELETE` | `/nrd-updates/proposals/{proposalId}` | Soft-delete a draft. | `Perm_NRDUpdateProposal_Delete` | Analyst, `NMDB_Manager` | Release locks and soft-delete linked edits. |

### Cell edits

| Method | Endpoint | Description | Permission | Role | Comments |
| --- | --- | --- | --- | --- | --- |
| `GET` | `/proposals/{proposalId}/edits` | List cell edits. | `Perm_NRDUpdateProposal_Read` | Analyst, `NMDB_Manager` | Return edits for the selected proposal. |
| `GET` | `/proposals/{proposalId}/edits/{cell_edit_id}` | Get one cell edit. | `Perm_NRDUpdateProposal_Read` | Analyst, `NMDB_Manager` | Look up the edit in its parent proposal. |
| `POST` | `/proposals/{proposalId}/edits` | Add a cell edit. | `Perm_NRDUpdateProposal_Create` | Analyst, `NMDB_Manager` | Adding another column on the same row failed (4.2). |
| `PUT` | `/proposals/{proposalId}/edits/{editId}` | Update a proposed value. | `Perm_NRDUpdateProposal_Update` | Analyst, `NMDB_Manager` | Only draft edits can be changed. |
| `DELETE` | `/proposals/{proposalId}/edits/{editId}` | Soft-delete a cell edit. | `Perm_NRDUpdateProposal_Delete` | Analyst, `NMDB_Manager` | Draft only. Exclude the edit from submission. |

### Review and ownership

| Method | Endpoint | Description | Permission | Role | Comments |
| --- | --- | --- | --- | --- | --- |
| `POST` | `/proposals/{proposalId}/submit` | Submit a draft for review. | `Perm_NRDUpdateProposal_Create` | Analyst, `NMDB_Manager` | Require an active edit and set `PENDING_APPROVAL`. |
| `POST` | `/proposals/{proposalId}/approve` | Approve a pending proposal. | `Perm_NRDUpdateProposal_Create` | `NMDB_Manager` | Approve all edits together. Keep locks until export. |
| `POST` | `/proposals/{proposalId}/reject` | Reject a pending proposal. | `Perm_NRDUpdateProposal_Create` | `NMDB_Manager` | Reject all edits together and release locks. |
| `POST` | `/proposals/{proposalId}/clear-dirty` | Clear dirty flags. | `Perm_NRDUpdateProposal_Create` | Analyst, `NMDB_Manager` | Refresh baseline values and preserve proposed values. |
| `POST` | `/proposals/{proposalId}/reassign` | Transfer draft ownership. | `Perm_NRDUpdateProposal_Create` | Analyst | **Major issue** — ownership transfer failed (4.3). |

### Export batches

| Method | Endpoint | Description | Permission | Role | Comments |
| --- | --- | --- | --- | --- | --- |
| `POST` | `/batches` | Create an export batch. | `Perm_NRDUpdateProposal_Export` | `NMDB_Manager` | Include at least one approved proposal. |
| `GET` | `/batches` | List export batches. | `Perm_NRD_Export_Read` | Analyst, Export Manager | Include the status of each batch. |
| `GET` | `/batches/{batchId}` | Get batch details. | `Perm_NRD_Export_Read` | Analyst, Export Manager | Include the selected proposals. |
| `POST` | `/batches/{batchId}/export` | Export the batch. | `Perm_NRD_Export_Execute` | Export Manager | Generate the package and release locks after export. |

### Design notes

F002 allows one active proposal to lock a given row. Swagger specifies that `EDIT` acquires the lock on the first edit to that row. `ADD_RELATION` requires no row lock because the row does not yet exist.

A dirty flag indicates a change in the underlying reference data. F002 allows dirty proposals to proceed through approval and export. Clearing a dirty flag preserves the proposed value. Orphaned proposals are soft-deleted and cannot be exported.

### 4.1 Create Proposal – multiple columns on the same row

`POST /nrd-updates/proposals`

**Observed.** During draft creation, QA tried to change multiple columns of one row using a comma-separated list of column names in an `EDIT` request. The API returned an error. Edits for different rows in the same proposal succeeded.

**Design comparison.** F002 models one field per cell edit and allows multiple edits in a proposal. It does not define a comma-separated format for `field_name`. The available evidence does not show whether separate `initial_edits` entries for the same row would succeed during creation.

### 4.2 Create Cell Edit – another column on the same row

`POST /nrd-updates/proposals/{proposal_id}/edits`

**Observed.** QA used the ID of an existing `DRAFT` to add an `EDIT` with the same `entity_type` and `entity_id` but a different `field_name`. The API returned an error. Adding edits for other rows, including rows in other tables, succeeded.

**Related to 4.1.** The second column failed even when QA submitted it as a separate cell edit. Both changes targeted the same draft, so the F002 restriction on competing proposals does not explain this result.

### 4.3 Reassign Proposal – major issue

`POST /nrd-updates/proposals/{proposal_id}/reassign`

**Expected.** An authorized draft owner can transfer the proposal and its locks to another user. The system records the ownership change for audit.

**Observed.** Every reassignment attempt failed, preventing the owner from handing the draft to another user.

**Identity check.** For an owner-initiated transfer, the API should read the authenticated caller’s `X-Username` on each request and compare it with the current owner (`locked_to`). The request body identifies the recipient in `to_user_id` and supplies the `reason`. QA suspects the owner check uses a hardcoded value. The cause remains unconfirmed.

### 4.4 Create Proposal – creator identity recommendation

`POST /nrd-updates/proposals`

**Observed.** The creation request included `X-Username: asdf` and a separate `original_owner_id` of `"string"` in the body. The response contained `"string"` for both `original_owner_id` and `locked_to`. The captured request and response appear in 4.5.

**Recommendation.** Remove `original_owner_id` from the creation request body. Derive the creator and initial owner from the authenticated `X-Username` header. After reassignment, `original_owner_id` should still identify the creator while `locked_to` identifies the current owner.

### 4.5 Create Proposal – potential issue with `ADD_RELATION` validation

`POST /nrd-updates/proposals`

**Observed.** For `nrd_tact_connection_type`, QA supplied only the Swagger placeholder keys `additionalProp1`, `additionalProp2` and `additionalProp3` in `relation_data`. The API returned **HTTP 201 Created** with a new `DRAFT` and echoed all three keys. It did not flag them as unknown columns.

**Risk.** Some NRD tables have 30–40 columns. The Swagger example gives no table-specific list of allowed columns, required values or dependencies. A user who supplies two or three valid fields may still omit a dependent field required by the table. Accepting these requests can create unnecessary drafts and make it difficult for a reviewer to assess the whole proposal.

**Design comparison.** Swagger describes `relation_data` as the full new row. F002 specifies JSONB storage but does not define table-specific validation rules or an error status. The capture shows creation only. Approval and export outcomes for this draft are unknown.

#### Captured request – 14 December 2026

```http
POST /nrd-updates/proposals
X-Username: asdf
Content-Type: application/json
```

```json
{
  "original_owner_id": "string",
  "initial_edits": [
    {
      "entity_type": "nrd_tact_connection_type",
      "delta_type": "ADD_RELATION",
      "proposed_value": "string",
      "value_type": "string",
      "field_label": "string",
      "relation_data": {
        "additionalProp1": "string",
        "additionalProp2": "string",
        "additionalProp3": "string"
      }
    }
  ]
}
```

#### Actual response excerpt – HTTP 201 Created

```json
{
  "original_owner_id": "string",
  "locked_to": "string",
  "status": "DRAFT",
  "cell_edits": [
    {
      "entity_type": "nrd_tact_connection_type",
      "entity_id": null,
      "field_name": null,
      "delta_type": "ADD_RELATION",
      "relation_data": {
        "additionalProp1": "string",
        "additionalProp2": "string",
        "additionalProp3": "string"
      }
    }
  ]
}
```

## 5. Bruno Tests

No Bruno execution report was available. The tester reported the failures in sections 4.1–4.3 without exact HTTP status codes or error bodies. Sections 4.4 and 4.5 share one captured Swagger request and response.

## 6. QA Results Summary

| Section | Finding | Classification |
| --- | --- | --- |
| 4.1 | Create Proposal returned an error for comma-separated column names on one row. | Input format unspecified in F002 |
| 4.2 | Create Cell Edit failed for a different column on the same row in an existing draft. | Related functional issue |
| 4.3 | The draft owner could not transfer ownership to another user. | **Major issue – open** |
| 4.4 | The creation response reflected the owner supplied in the body despite a different username in the header. | Recommendation |
| 4.5 | The API created a draft from placeholder keys in `relation_data`. | Potential data quality issue |

**QA status.** The tester completed execution across all 19 operations. Reassignment remains blocked in the tested cases. Final sign-off is pending.
