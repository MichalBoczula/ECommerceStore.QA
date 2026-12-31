# Reading captured operation evidence

The internal async function `read_technical_evidence(reader, session, body)` returns
the published BA process and a `TechnicalEvidence` projection for Products
`GET /mobile-phones`. The [planning input endpoint](../README.md#prepare-enriched-input-for-products)
uses this reader only for new version 2 inputs. The planning service saves the
projection alongside the original draft and E2E pins. Version 1 keeps the original read path.

Pass an author session, the three existing BA pins in a PlanRequest and a
BaHandoffClient configured for the trusted BA origin. The reader verifies
the published handoff before requesting its draft's evidence exchange. It uses
the BA session for both GETs and never follows a source URL or redirect.

The projector checks the exchange identity, snapshot, source paths, commits and
bundle digests. It resolves selected OpenAPI fields locally and pairs cited,
passing Allure records with BDD examples by normalized action, outcome and
amount. An execution status describes a historical result. It does not imply
a new run or a ready fixture. Ambiguous or missing cases produce gaps without
borrowing facts from another variant. The profile only understands the producer's
current English step vocabulary and table shapes.

Serialize with `model_dump(mode="json", by_alias=True)` and the existing
`canonical_json` helper. A projection larger than 64 KiB raises
`ExchangeTooLargeError`. Invalid mandatory evidence raises `BaHandoffError`.
Transport errors and unavailable dependencies raise `E2EUnavailableError`.
The reader does not persist inputs or contact Foundry.

Run `uv run --locked pytest -q tests/test_technical_evidence.py` for the
synthetic HTTP and projection tests. No Azure credentials are needed.
