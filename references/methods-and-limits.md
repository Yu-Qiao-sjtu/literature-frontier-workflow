# Migrated methods and their limits

The routines implement established algorithms for record/citation parsing, annual cohort indicators, keyword and thematic evolution, and independent-Python SVA. They do not infer scientific eligibility, evidence quality or topic lifecycles through a generic score. The numerical routines contain no study-specific directory or absolute data path. A source fingerprint for the independent Python SVA algorithm is retained in the SVA manifest for provenance; this does not establish native CiteSpace equivalence.

## Corpus preparation

WoS `UT` is the primary identifier. Records with nonempty identical normalized titles are deduplicated with the original tie-break: visible repeated-year DOI penalty, field count, metadata completeness (`PD`, `EA`, `AR`, `OA`, `PM`, `DI`), then UT. Missing or punctuation-only titles do not establish duplicate identity and remain Agent-pending. Every raw record remains in the decision ledger. The strict corpus gate requires a complete review row and `strict_review/high/needs_full_text=no` for inclusion. With a supplied candidate list, every candidate must have completed strict review and every included UT must belong to it.

Semantic adjudication remains with the Agent and is never replaced by domain-specific lexical eligibility rules. `prepare` automates only D01 selection. It does not decide whether a title, acronym, document type or intervention belongs to the field. Annual slices are written and reparsed, with UT order/membership checks rather than hardcoded numeric assertions.

## Annual publications and citations

`PY` determines publication cohort. Consecutive calendar years from the smallest to largest known PY include zero-publication rows; missing/invalid PY is not guessed. For manual analysis year $A$:

$$\operatorname{CitableYears}=A+1-PY$$

A nonpositive or unknown denominator produces a missing record/cohort rate, not zero. LCS is the number of distinct supplied-source records citing a target; a source-target pair is counted once per citing document and self-citation is excluded. TC is the WoS count snapshot. In the source-compatible calculation, absent empty TC contributes zero and is separately reported as a limitation.

Annual local links try DOI, then `WOS:` UT, then an author-year-source-volume-page key and a shorter bibliographic key when those are unique. Matching evidence is exported. Do not confuse this LCS reconstruction with the different full-normalized-reference identity in SVA or with the historical evolution of citation networks.

For each cohort, NP is record count, TLCS/TGCS are cohort sums, and the reported arithmetic means are divided by NP and, when defined, citable years. They are **not** citations received during that calendar year. The robust descriptor is:

$$z_r=0.67448975\frac{x-\operatorname{median}(x)}{\operatorname{MAD}(x)}$$

Zero MAD means missing robust z. Descriptive flags encompass local peaks, growth of at least 50% (with the source NP workload condition of at least 5 articles), and robust z at least 3.5. These are not hypothesis tests, automatically established change points or causality. The source figure's manually selected six representative years are not rediscovered by this annual module. Mathematical turning-point or significance claims need a separately justified method, more appropriate data and explicit uncertainty.

## Figure 4B thematic evolution

Themes use `DE`, not the scored SVA reference network. Cleaning records original/basic/canonical keywords, rule, source field and inclusion state. A profile has no automatic authority over semantic meaning; it is the domain reviewer/Agent's explicit mapping and must not be reused silently across fields.

For each explicit period:

1. Remove isolated terms after canonicalization and profile exclusions. Count per-term document frequency.
2. Select the top 30 terms by descending frequency then lexical order.
3. Form the full pairwise co-word graph; an edge weight is the number of period documents containing both terms.
4. Use weighted Louvain with `resolution=0.9`, `seed=42`; sort local communities and retain at most four.
5. The two representative keywords are the highest-frequency members, not automatically valid scientific labels. A node contains the distinct UTs having any retained member keyword; nodes can overlap in documents.

Across two adjacent periods, candidate links require at least one shared keyword and:

$$\operatorname{inclusion}=\frac{|K_s\cap K_t|}{\max(1,\min(|K_s|,|K_t|))}\geq 0.15$$

Candidate strength during selection is the sum over shared terms of the minimum period-specific document frequency, floored at 1. Rank candidates by shared count, inclusion and this value. Preserve the strongest successor. A secondary/split link requires at least two shared terms, inclusion at least 0.25 and shared count at least one third of the strongest successor's. The final displayed flow width is shared-keyword count; the candidate minimum-frequency sum is also retained explicitly in the migrated table.

This is the actual Figure 4B logic, not Figure 4A's Ward clustering of prevalence profiles. Do not mix their cluster labels or algorithms.

Do not infer identity between newly computed theme outputs and previously approved historical tables without reconciling the source corpus, reviewed profile, graph construction and runtime environment. Preserve the evidence states separately; any decision about updating an approved figure, result narrative or manuscript must be explicit and based on a fresh review. Routine migration must not overwrite those materials.

Theme flow supports continuity/split hypotheses only. Missing DE keywords, period coverage, exclusion lists, threshold choices and alternative Louvain partitions can change visibility. Absence or emergence of a node does not by itself demonstrate a theme lifecycle.

## Independent-Python SVA

This source-derived implementation is not native CiteSpace SVA. For every citing paper $Y$, it uses a five-year baseline $[Y-5,Y-1]$. In each baseline year it chooses up to 100 normalized references by descending within-year citing-document frequency with lexical tie-breaking, then unions those selections. Reference identity is the terminal DOI where present; otherwise a fully normalized form of the reference string. The paper's target references are the deduplicated sorted normalized keys.

Co-citation pairs increment integer edge weights. Isolates are removed. A baseline is eligible only if it has at least 20 source documents, 20 nodes, 20 edges and 2 Louvain communities. Weighted Louvain uses seed 42. Updated graphs preserve baseline communities.

Construction order is part of this implementation's reproducibility record: baseline years are traversed in ascending order, records within each year retain input order, and normalized reference keys are sorted within each record. Equivalent nodes, edges and weights do not by themselves guarantee the same Louvain partition. A fixed seed does not make alternative graph insertion order or software versions interchangeable; compare actual community membership and retained per-record values when comparing implementations.

Definitions follow the source exactly:

- MCR uses **unweighted** modularity before/after the added reference pairs and equals $100(Q_0-Q_1)/Q_0$.
- CL is the relative change in weighted cross-community linkage multiplied by the proportion of the target's references serving as endpoints of new cross-community links. If the denominator is unavailable, it remains unscored.
- Betweenness is exact, unnormalized, and computed without weights (`weight=None`) for baseline and updated graphs. CKL uses baseline nodes. Centralities have a $10^{-6}$ floor, both distributions are normalized, and CKL is $\sum p\log(p/q)$. It is set to zero only under the source near-zero threshold.

Only finite, strictly positive MCR, CL and CKL receive harmonic scores:

$$\operatorname{Harmonic}=\frac{3\,MCR\,CL\,CKL}{MCR\,CL+MCR\,CKL+CL\,CKL}$$

The denominator must also be positive. Otherwise the row remains unscored/NaN. Top candidates sort descending Harmonic then UT. Missing scores are not zero, and an empty top list can reflect insufficient baseline rather than lack of scientific novelty.

Parallel execution partitions **whole exact year tasks**, restores the original input order and verifies completeness. It neither samples references nor approximates betweenness. Runtime depends strongly on corpus size, yearly reference structure, host and graph density.

## Native Burst and Sigma

Burst/Centrality are accepted only as provided native columns. The native-derived quantity is

$$\Sigma=(C_B+1)^{\operatorname{Burst}}$$

This does not independently regenerate Kleinberg strengths, establish native-version equivalence or validate the separate Python SVA. Native recent-Burst years must be supplied explicitly. The earlier project script's isolated comparison was a Python-table arithmetic check, not an independent native CiteSpace verification.

## Interpretation

Annual/citation calculations describe one bounded corpus and one export snapshot. Keywords and co-word links induce graph structure, not scientific causation. SVA/Burst/Sigma nominates candidates for reading, not verified first discoveries. A frontier/gap claim must trace to source fields/full text and preserve contrary evidence, read-coverage limits, unresolved eligibility questions and temporal scope.
