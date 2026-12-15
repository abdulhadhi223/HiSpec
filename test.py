# NRD Update Nominations – QA Closeout

## 1\. Introduction

QA exercised **all 19 documented API operations** for NMDB feature F002\. **One major finding remains open\.** The Create Proposal API returned HTTP 201 and created a draft even though the `ADD_RELATION` edit contained only placeholder keys in `relation_data`\.

**We recommend holding sign\-off** until QA verifies the agreed validation rules or the feature owner accepts the risk\.

## 2\. Feature Summary

Users propose changes to NRD reference data through the Launch Portal\. NMDB stores proposed changes separately from the master data\. A reviewer approves or rejects the entire proposal\. Approved proposals can then be nominated for export\.

- **Draft\.** An analyst can propose changes to multiple rows using `EDIT`, `ADD_RELATION` or `REMOVE_RELATION`\.
- **Review\.** Submission requires at least one active edit\. Submitted edits become read\-only\. Rejection releases the entity locks\.
- **Nomination and export\.** A batch contains one or more approved proposals\. Successful export releases the associated locks\.

**A single incomplete relation can delay an entire proposal\.** Reviewers must evaluate all edits together, and repeated requests can create unnecessary drafts\.

## 3\. Feature Scope

### In scope

- Proposal creation, retrieval, filtering and deletion, including ownership and entity locks\.
- Cell edits, submission, approval, rejection, dirty flag handling and reassignment\.
- Export batch creation, listing, retrieval and export, including the API requests and responses\.

### Out of scope

Launch Portal screens, the external system’s processing of exported data and changes to the master extract fall outside this review\. The API tables list the intended permissions\. Separate access\-control and database test results were not supplied\.

**Basis for this review\.** F002 – NRD Update Nominations, the tester’s execution summary and the Swagger request and response dated 14 December 2026\.

## 4\. APIs Tested

The tables follow the F002 API Definitions and Permissions section\. Comments describe expected behavior unless marked as a finding or retest\.

### Proposals

|Method  |Endpoint                             |Description                        |Permission                     |Role                   |Comments                                                    |
|--------|-------------------------------------|-----------------------------------|-------------------------------|-----------------------|------------------------------------------------------------|
|`POST`  |`/nrd-updates/proposals`             |Create a draft and lock the entity.|`Perm_NRDUpdateProposal_Create`|Analyst, `NMDB_Manager`|**Major finding. `ADD_RELATION` accepted placeholder keys.**|
|`GET`   |`/nrd-updates/proposals`             |List and filter proposals.         |`Perm_NRDUpdateProposal_Read`  |Analyst, `NMDB_Manager`|Covers all entity types.                                    |
|`GET`   |`/nrd-updates/proposals/{proposalId}`|Get proposal details.              |`Perm_NRDUpdateProposal_Read`  |Analyst, `NMDB_Manager`|Includes status, owner and summary.                         |
|`GET`   |`/nrd-updates/proposals/approved`    |List approved proposals.           |`Perm_NRDUpdateProposal_Read`  |Analyst, `NMDB_Manager`|Eligible for nomination to a batch.                         |
|`DELETE`|`/nrd-updates/proposals/{proposalId}`|Soft-delete a draft.               |`Perm_NRDUpdateProposal_Delete`|Analyst, `NMDB_Manager`|Release locks and soft-delete linked edits.                 |

### Cell edits

|Method  |Endpoint                                      |Description             |Permission                     |Role                   |Comments                                       |
|--------|----------------------------------------------|------------------------|-------------------------------|-----------------------|-----------------------------------------------|
|`GET`   |`/proposals/{proposalId}/edits`               |List cell edits.        |`Perm_NRDUpdateProposal_Read`  |Analyst, `NMDB_Manager`|Return edits for the selected proposal.        |
|`GET`   |`/proposals/{proposalId}/edits/{cell_edit_id}`|Get one cell edit.      |`Perm_NRDUpdateProposal_Read`  |Analyst, `NMDB_Manager`|Look up the edit in its parent proposal.       |
|`POST`  |`/proposals/{proposalId}/edits`               |Add a cell edit.        |`Perm_NRDUpdateProposal_Create`|Analyst, `NMDB_Manager`|Draft only. Retest relation validation here.   |
|`PUT`   |`/proposals/{proposalId}/edits/{editId}`      |Update a proposed value.|`Perm_NRDUpdateProposal_Update`|Analyst, `NMDB_Manager`|Draft only. Retest if relation data can change.|
|`DELETE`|`/proposals/{proposalId}/edits/{editId}`      |Soft-delete a cell edit.|`Perm_NRDUpdateProposal_Delete`|Analyst, `NMDB_Manager`|Draft only. Exclude the edit from submission.  |

**Route notation\.** F002 shows `/nrd-updates` on the first five routes only\. Paths and ID names follow the design\. Swagger confirms the full creation path\.

### Review and ownership

|Method|Endpoint                             |Description                |Permission                     |Role                   |Comments                                             |
|------|-------------------------------------|---------------------------|-------------------------------|-----------------------|-----------------------------------------------------|
|`POST`|`/proposals/{proposalId}/submit`     |Submit a draft for review. |`Perm_NRDUpdateProposal_Create`|Analyst, `NMDB_Manager`|Require an active edit and set `PENDING_APPROVAL`.   |
|`POST`|`/proposals/{proposalId}/approve`    |Approve a pending proposal.|`Perm_NRDUpdateProposal_Create`|`NMDB_Manager`         |Approve all edits together. Keep locks until export. |
|`POST`|`/proposals/{proposalId}/reject`     |Reject a pending proposal. |`Perm_NRDUpdateProposal_Create`|`NMDB_Manager`         |Reject all edits together and release locks.         |
|`POST`|`/proposals/{proposalId}/clear-dirty`|Clear dirty flags.         |`Perm_NRDUpdateProposal_Create`|Analyst, `NMDB_Manager`|Refresh baseline values and preserve proposed values.|
|`POST`|`/proposals/{proposalId}/reassign`   |Transfer draft ownership.  |`Perm_NRDUpdateProposal_Create`|Analyst                |Record the ownership change for audit.               |

### Export batches

|Method|Endpoint                   |Description            |Permission                     |Role                   |Comments                                            |
|------|---------------------------|-----------------------|-------------------------------|-----------------------|----------------------------------------------------|
|`POST`|`/batches`                 |Create an export batch.|`Perm_NRDUpdateProposal_Export`|`NMDB_Manager`         |Include at least one approved proposal.             |
|`GET` |`/batches`                 |List export batches.   |`Perm_NRD_Export_Read`         |Analyst, Export Manager|Include the status of each batch.                   |
|`GET` |`/batches/{batchId}`       |Get batch details.     |`Perm_NRD_Export_Read`         |Analyst, Export Manager|Include the selected proposals.                     |
|`POST`|`/batches/{batchId}/export`|Export the batch.      |`Perm_NRD_Export_Execute`      |Export Manager         |Generate the package and release locks after export.|

### Design notes for QA

F002 describes a single owner per proposal and a unique lock per entity\. Its earlier assumptions also mention simultaneous editing\. Confirm whether that applies only before a draft is saved\. The captured response alone does not establish lock behavior\.

A dirty flag indicates a change in the underlying reference data\. F002 allows dirty proposals to proceed through approval and export\. Clearing a dirty flag preserves the proposed value\. Orphaned proposals are soft\-deleted and cannot be exported\.

### 4\.1 Major finding – `ADD_RELATION` accepts placeholder fields

**`POST /nrd-updates/proposals`** returned **HTTP 201 Created** and a new proposal ID\. The response shows a `DRAFT` with all three placeholder keys unchanged\. None of the supplied keys identifies the intended relation for `nrd_tact_connection_type`\.

#### Swagger request body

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

**Evidence\.** Swagger shows a draft created on 14 December 2026 at 16:59:46 UTC\+04:00\. The capture does not show an approval or export attempt\.

#### Expected behavior and impact

Validate `relation_data` against the entity’s permitted fields, types, required inputs and references\. Even two or three valid fields may omit a dependent field, leaving the reviewer unable to assess the full proposal\.

**Recommended response\.** Reject unsupported fields before saving the draft\. Identify the failing edit and keys\. A rejected request should leave no new proposal, edits or locks\. F002 defines JSONB storage but leaves the field rules and error code unspecified\.

#### Suggested validation response – HTTP 422 &#40;illustrative&#41;

```json
{
  "detail": [
    {
      "loc": [
        "body",
        "initial_edits",
        0,
        "relation_data"
      ],
      "msg": "Unsupported fields for nrd_tact_connection_type: additionalProp1, additionalProp2, additionalProp3.",
      "type": "invalid_relation_data"
    }
  ]
}
```

## 5\. Bruno Tests

These proposed Bruno tests cover the Swagger finding and related risks\. No Bruno results are recorded for this review\.

|Test case                     |Request or setup                                                                  |Expected result                                                                                   |
|------------------------------|----------------------------------------------------------------------------------|--------------------------------------------------------------------------------------------------|
|**Placeholder keys**          |Replay the captured request with all three placeholder keys.                      |Reject it and identify the unsupported keys in `initial_edits[0].relation_data`.                  |
|**Incomplete relation**       |Keep two or three valid fields but omit a required dependent field.               |Name the missing field and explain which other field makes it mandatory.                          |
|**Invalid combination**       |Supply known fields whose values violate a cross-field rule.                      |Identify the conflicting fields, even when each value is valid on its own.                        |
|**Invalid value or reference**|Try a wrong type, a forbidden `null` or an unknown reference in separate requests.|Reject each invalid value at its field path. Check reference rules where applicable.              |
|**Mixed edits**               |Submit one valid edit and one invalid relation in a single request.               |Identify the failing edit by index. Leave no partial proposal, cell edits or new locks.           |
|**Valid relation**            |Provide all required inputs for a supported entity. Omit generated fields.        |Return HTTP 201 with a `DRAFT` and the expected relation. Confirm that the draft can be submitted.|

**Validation timing\.** Reject unknown keys at creation\. If partially complete drafts are allowed, block submission until all required fields and dependencies are valid\. Repeat the relevant cases when adding or updating a cell edit\.

## 6\. QA Results Summary

|Area                   |Summary                                                                               |Status                       |
|-----------------------|--------------------------------------------------------------------------------------|-----------------------------|
|**Proposal creation**  |The `ADD_RELATION` request created a draft with unsupported placeholder fields.       |**Major issue open**         |
|**Other 18 operations**|The tester exercised the remaining proposal, cell edit, workflow and batch operations.|No other major issue reported|
|**Regression testing** |Repeat the negative cases and the valid control after the validation change.          |Pending retest               |

**QA status\.** Testing is complete with one major finding open\. Sign\-off is pending retest or risk acceptance\.

**Closure evidence\.** Record the agreed field rules, the corrected error response and a successful valid request\. Confirm that rejected requests leave no new records or locks\. If the risk is accepted, record the owner’s decision\.
