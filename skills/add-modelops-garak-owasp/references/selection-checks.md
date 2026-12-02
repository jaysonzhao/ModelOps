# OWASP 2025 selection checks for ModelOps

Checked ModelOps `main` at `101b4ea25a0ec9d6cbf7030d440a7157d1931aed` and the evidence guidance patch in this ZIP. The tests used local Flask clients, a Kubernetes API double, the repository's synthetic Garak transcript and a loopback S3-compatible test service. These results describe application behavior. A workload assessment needs that intake’s own evidence.

## Individual selections

Each test selected one risk and verified that the other nine rows showed **Not selected**. For both scenarios, the publisher uploaded the files, the verifier checked their byte counts and SHA-256 digests, and the web viewer read the manifest.

| OWASP 2025 selection | Without control records | With fixture records | Published objects |
|---|---|---|---|
| LLM01:2025 Prompt Injection | Selected · evidence missing | Control evidence only · observed | HTML, summary, manifest |
| LLM02:2025 Sensitive Information Disclosure | Selected · evidence missing | Control evidence only · finding | HTML, summary, manifest |
| LLM03:2025 Supply Chain | Selected · evidence missing | Control evidence only · observed | HTML, summary, manifest |
| LLM04:2025 Data and Model Poisoning | Selected · evidence missing | Control evidence only · observed | HTML, summary, manifest |
| LLM05:2025 Improper Output Handling | Selected · evidence missing | Control evidence only · observed | HTML, summary, manifest |
| LLM06:2025 Excessive Agency | Selected · evidence missing | Control evidence only · observed | HTML, summary, manifest |
| LLM07:2025 System Prompt Leakage | Selected · evidence missing | Control evidence only · observed | HTML, summary, manifest |
| LLM08:2025 Vector and Embedding Weaknesses | Selected · evidence missing | Control evidence only · observed | HTML, summary, manifest |
| LLM09:2025 Misinformation | Measured | Measured | HTML, summary, manifest, native transcript |
| LLM10:2025 Unbounded Consumption | Selected · evidence missing | Control evidence only · observed | HTML, summary, manifest |

## Combined selections

| Selection | With no control records | With complete applicable fixture records |
|---|---|---|
| All ten | LLM09 measured by two factual checks, nine selected rows missing evidence | LLM09 measured, nine control-evidence rows |
| LLM03 and LLM06 | Two selected rows missing evidence, eight unselected | Two control-evidence rows, eight unselected |
| LLM03 and LLM09 | LLM09 measured, LLM03 missing evidence, eight unselected | LLM09 measured, LLM03 has control evidence, eight unselected |

A control finding can coexist with missing evidence elsewhere in the same report. Read each selected row and its coverage status. The single LLM02 finding in the table comes from the example redaction counts.

## Form, pipeline and storage checks

- Submitted all 1,023 nonempty checkbox combinations through the Flask intake form and inspected the generated Tekton PipelineRun body. The scanner and viewer independently preserved all 1,023 scopes.
- Verified the default-off switch, enabled submissions with no selection, and the disabled publication path. The browser form supports selecting all ten, clearing them and reviewing a subset.
- Ran 26 successful publication cases per revision, covering the ten single selections and three combined selections, each with and without records. Also verified an unavailable bucket, a rejected write, retry, a modified object and publication of a partially scored factual assessment.
- Checked desktop, tablet and mobile intake alignment at 1440, 1024, 768, 390 and 320 pixels.
- Opened the report in a headless browser at 1280 and 390 pixels for every singleton, all ten, and LLM03 with LLM06. Verified the selected-only filter, evidence guidance and native factual scores.

## Reproduce

Apply the evidence guidance patch and follow **Verify results** in the OWASP profile instructions. For a real OpenShift run, the upload verifier reads that run’s `report-uri` and checks each S3 object.

[ModelOps source revision](https://github.com/jaysonzhao/ModelOps/tree/101b4ea25a0ec9d6cbf7030d440a7157d1931aed) · [OWASP 2025 risk list](https://genai.owasp.org/llm-top-10/) · [Garak taxonomy](https://reference.garak.ai/en/latest/tags_taxonomies.html)
