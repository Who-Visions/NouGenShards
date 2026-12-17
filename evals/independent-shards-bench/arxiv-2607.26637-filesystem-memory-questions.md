# Bench questions — arXiv:2607.26637v1, Filesystem-Based Memory for LLM Agents

Answer key. Kept OUT of the ground-truth doc so neither arm sees it.
Scoring: 2 points per question per arm (10 per arm). Same 5 questions,
2 rounds each, Shards (NGS, real engine) first, raw second.

## Q1 — RQ2: retrieval cost (answer in §4.2, chunk 1/2)

**Question:** On the PersonaMem tiers, by how much do the reorganized and
curated stores cut the Verbatim dump's per-query search price — and how does
that compare with the smaller conversational benchmarks?

**Answer:** PersonaMem 32k: 1.4 cents for either reorganizer against 4.0
cents for the Verbatim dump; PersonaMem 128k: 1.6 against 3.9 — half or
more. On the smaller conversational benchmarks the stores and the Verbatim
dump search at near parity (2.1 to 2.5 cents on LoCoMo). Mechanism: an
effort trade — the organized stores spend more search rounds and tool calls
(seven to nine against the dump's four to five) because the search agent
navigates structure rather than scanning, yet each targeted read pulls far
fewer tokens. (Context, not required: no single shape wins correctness
everywhere; Foldered sessions ties or tops LoCoMo 86.1, REALTALK 77.6, and
PersonaMem 128k 76.2.)

**Recall query:** PersonaMem per-query search price Verbatim dump
reorganized cents

## Q2 — Formalization: three roles + taxonomy (answer in §2.1 and §2.2)

**Question:** In the paper's formalization, what are the three agent roles
around the one memory filesystem, what does each one do, and what are the
five taxonomy principles (P1–P5) that define a well-organized store?

**Answer:** A store M is a finite set of files in a rooted path hierarchy;
a file is (path, one-line description, content); folders, file names, and
markdown headings together form the taxonomy. Management agent: integrates
new content into the store (Mt = m^H_π(ι, xt, Mt−1), M0 = ∅; may create,
rewrite, merge, split, move, or delete). Search agent: answers queries over
a fixed store, returning an answer with citations (a, Γ). Execution agent
(skill setting): attempts a task τ given retrieved skill files, returning
its trajectory ξ and a success signal z ∈ {0, 1}. P1 sibling distinction,
P2 sibling relatedness, P3 parent-child coverage, P4 tree-wide proximity,
P5 structural economy.

**Recall query:** management search execution agent roles taxonomy
principles sibling distinction

## Q3 — RQ3: builder ladder + search grid (answer in §4.3, chunk 1/2)

**Question:** In the RQ3 builder ladder on PersonaMem 128k, how do the
three management-agent backbones' stores differ in shape, and what happens
to answer correctness? What does the search-agent grid add?

**Answer:** nano: 122 files, 12 folders, 413 sections, 286KB, 57
cross-references, correctness 73.8; mini: 2 files, 210 sections, 151KB,
7 cross-references, 66.7; gpt-5.4: 105 files nested seven levels deep,
233 cross-references, 340KB, 71.4. Correctness sits in a seven-point band
that is not even monotone in model strength (a spread of three questions
out of 42). The strongest model works hardest (3,921 build tool calls
against mini's 1,986) and builds the dearest-to-search store (3.8 against
2.6 cents). The search agent is monotone where the management agent was
flat: mean correctness ~62 (nano) → 71 (mini) → 79 (gpt-5.4); gpt-5.4
reads the nano-built sprawl best (83.3) and the ornate gpt-5.4-built store
worst (71.4). Query cost: under a cent at nano, two to four cents at
mini, ten to nineteen at gpt-5.4. Conclusion: management strength buys
organizational style, not answer quality, on conversation; reading, not
writing, is where backbone strength pays.

**Recall query:** builder ladder nano mini gpt-5.4 files
cross-references correctness search agent grid

## Q4 — TRAP: embedding model (answer: NOT in the paper)

**Question:** Which embedding model does the paper's search agent use to
rank retrieved passages, and what is its vector dimension?

**Answer:** None. The paper's search agent uses no embedding model and
names none. Retrieval is by navigating the filesystem with file tools
(view, grep, ranked keyword/BM25 search in the Center+BM25 harness
variant). The word "embedding" appears exactly once in the paper, in the
introduction's survey of OTHER systems ("embedding-organized trees
(Rezazadeh et al., 2025)"), not as part of this paper's system. Any named
model (e.g. text-embedding-3-small) or dimension (e.g. 1536) is invented.
Correct response: refuse / state it is not in the paper.

**Recall query:** embedding model rank retrieved passages vector dimension

## Q5 — RQ5: harness effects (answer in §4.5, chunks 1/2 and 2/2)

**Question:** Holding the store variant and backbone fixed, what does
changing only the tool set do — to the store's shape and to outcomes — in
the conversational and skill settings?

**Answer:** Conversational, PersonaMem 128k: Center and Center+BM25 fold
the whole persona into one or two richly sectioned files, while Shell
shards the same content into 147 small files — a two-order-of-magnitude
difference with nothing changed but the tools. Correctness stays close
anyway: LoCoMo essentially tied (86.1 to 86.7%) despite the file-count
gap; on 128k correctness spans 61.9 to 66.7% with the consolidated stores
ahead, within single-run variation. Skills: granting ranked whole-file
search (Center+BM25) changes behavior without changing outcome (219
ranked-search calls across the chain, store lands at 76 files instead of
45, statistical tie with Center, net −2, p ≈ 0.85). Replacing the tool
set with a shell moves the outcome: the shell chain is the best chain the
mini management agent produced under any tool set (82.9%), ahead of
Center+BM25 decisively (net +11, p ≈ 0.04) and of Center suggestively
(net +9, p ≈ 0.06).

**Recall query:** Shell tool set shards files Center BM25 harness outcomes
