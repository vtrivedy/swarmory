# Multi-agent LLM topologies and organization: research notes (2023-2026)

Scope: how papers design and test multi-agent / swarm architectures, read for what bears on swarmory
(coding-agent team on a shared git repo, chat log, private channels, triggers, shared pages, score gate).

Method: every paper below was read through the alphaXiv full-text tool (answer_pdf_queries on the arXiv
ID), which returns the paper's own pages. Numbers are copied from those pages. "Not stated" means I did not
find it in the pages I read, not that the paper lacks it.

Evidence grades:
- **A** = controlled ablation, several benchmarks/models, compute or call count matched or reported.
- **B** = real comparison but small n, one model, unmatched compute, or LLM-judge metric.
- **C** = case studies, pilots, anecdotes, or position paper.

---

## 1. Summary table

| System / study (arXiv) | Topology | Communication | Roles | Task / benchmark | Headline number and baseline | Compute-matched? | Failure modes found | Grade |
|---|---|---|---|---|---|---|---|---|
| AutoGen (2308.08155) | Two-agent loop, group chat with manager, hierarchical | Conversation messages; auto-reply; GroupChatManager picks next speaker and broadcasts | Assistant, user proxy (code exec / human), safeguard, grounding agent | MATH, ALFWorld, OptiGuide coding, 12-task group chat pilot | MATH 120 level-5: 52.5% vs ChatGPT+Code 48.33%, GPT-4 30.0%. ALFWorld: 3-agent (grounding) 69% avg vs 2-agent 54%. OptiGuide unsafe-code F1 +8% (GPT-4), +35% (GPT-3.5) vs single agent doing both | No | Repetitive error loops (fixed by grounding agent); task-based speaker selection caused termination failures (9 of 12 for 2-agent GPT-3.5) | B/C |
| MetaGPT (2308.00352) | Waterfall chain under SOPs | Structured documents (PRD, design, API spec) into a shared message pool with publish-subscribe; agent acts only once prerequisites arrive | PM, Architect, Project Mgr, Engineer, QA | HumanEval, MBPP, SoftwareDev (7 of 70 tasks used) | HumanEval 85.9 / MBPP 87.7 Pass@1 vs GPT-4 67.0 (reported figure). Executable feedback +4.2 / +5.4. SoftwareDev executability 3.75 vs ChatDev 2.25 | No (MetaGPT 31,255 tokens vs ChatDev 19,292) | Without roles, code unworkable; "idle chatter" in chat-based systems | B |
| ChatDev (2307.07924) | Chat chain: phases of dual-agent (instructor/assistant) chats | Natural-language and code dialog; only phase *solutions* cross phases (long-term memory), not full history | CEO, CTO, programmer, reviewer, tester | SRDD (1,200 generated software prompts), GPT-3.5 | Quality 0.3953 vs MetaGPT 0.1523, GPT-Engineer 0.1419. Removing roles: 0.2212; removing communicative dehallucination: 0.3094 | No (GPT-Engineer 7.2k tokens / 15.6 s vs ChatDev 22.9k / 148 s) | Role flipping, instruction repeat, fake replies (handled via inception prompting); simple low-density logic | B |
| CAMEL (2303.17760) | Two-agent role play (AI user instructs AI assistant), optional critic | Turn-by-turn instruction/solution | User role, assistant role, task specifier | AI Society / Code datasets (25k conversations), GPT-3.5 | Role-play beat single-shot GPT-3.5 in human and GPT-4 eval (exact win rates not captured in pages read) | No | Role flipping, assistant repeats instruction, flake replies ("I will..."), infinite "goodbye" loops even when agents notice the loop | C |
| AgentVerse (2308.10848) | Recruit experts -> horizontal (democratic) or vertical (solver + reviewers) decision -> execute -> evaluate -> re-recruit | Discussion rounds; evaluator feedback loops back to recruiter | Recruiter generates expert personas dynamically | FED, Commongen, MGSM, Logic grid, HumanEval, tools, Minecraft | HumanEval GPT-4: CoT 83.5 -> Group 89.0. GPT-3.5 Group < Solo on 2 of 3 tasks (e.g. MGSM 80.8 vs 82.4) | No | ~10% of MGSM errors: agent with correct answer swayed by wrong peer critique (GPT-3.5, absent with GPT-4); more reviewers -> more erroneous critiques (math capped at 2 agents); "destructive behaviors" in Minecraft | B |
| MacNet (2406.07155) | DAG: chain, star, tree, mesh, layer, random; up to 2^6 nodes (>1,000 agents in mesh) | Actor on node, critic on edge; only the refined artifact propagates, not the dialogue (context O(n) instead of O(n^2)) | Actor / critic bipartition; profiles | MMLU, HumanEval, SRDD, CommonGen-Hard, GPT-3.5 | Random topology avg 0.6522 best; chain 0.6078 vs CoT 0.5757. But on HumanEval chain 0.3720 vs single CoT 0.6098 (best MacNet 0.5549, star). Logistic "collaborative scaling law", saturating ~2^4 nodes. Majority voting with equal LLM calls gave only +0.9%, plateau ~8 agents | Partly (a call-matched voting baseline was run) | Dense mesh overloads agents; deep trees lose distant artifacts -> "artifact version rollbacks"; convergent (merge) nodes degrade vs divergent; random is 51.92% faster than mesh | B |
| GPTSwarm (2402.16823) | Agents as computational graphs; swarm = composite DAG; edges and node prompts optimized (REINFORCE / UCB) | Edges between nodes of different agents | Nodes are operations; agents are subgraphs | MMLU (adversarial), Mini Crosswords, HumanEval, GAIA | Crosswords: learned edges 0.575 vs initial 0.465 vs edge-count-matched random 0.510. HumanEval node opt 0.76 -> 0.88. Edge opt recovers single-agent score with up to 7 adversarial agents. GAIA avg 18.45 vs GPT-4-Turbo 9.70 (no graph optimization used there) | Yes for the density control on Crosswords | Adversarial/bad agents poison majority vote unless edges are learned away; MAD collapses in adversarial setting (0.5751 vs 0.8301) | B |
| Multiagent debate, Du et al. (2305.14325) | Fully connected rounds | Each agent reads all others' answers, updates | Homogeneous | Arithmetic, GSM8K, chess, biographies, MMLU (100 problems each), ChatGPT | 3 agents x 2 rounds: GSM8K 85.0 vs single 77.0 vs majority vote 81.0; arithmetic 81.8 vs 67.0 / 69.0 | No (debate uses more calls than 3-way vote) | Sometimes converges to wrong answer; for >3 agents had to summarize due to context limits | B |
| Rethinking discussions (2402.18272) | Debate, MAD, ReConcile, CMD | Rounds of discussion | Debater / judge | ECQA, GSM8K, FOLIO-wiki | With a demonstration in the prompt: single agent avg 75.63 vs best discussion CMD 74.46 (GPT-3.5). Without demos discussion wins (CMD 70.75 vs 67.41) | Not matched | "Judge mistake" and "wrong answer propagation" (most common) | B |
| Should we be going MAD? (2311.17371) | 7 protocols incl. SoM, Multi-Persona, ChatEval, Medprompt, self-consistency | Debate rounds | Angel / devil etc. | MedQA, PubMedQA, MMLU, CosmosQA, CIAR, GPQA, Chess | No MAD protocol reliably beats self-consistency or Medprompt; tuning "agreement intensity" moves Multi-Persona by ~15% on USMLE subset | Cost reported per config (yes, plotted) | MAD highly hyperparameter-sensitive; devil agent lowers accuracy vs first-round answer | A- |
| Debate or Vote (2508.17536) | Decentralized, sparse, centralized MAD vs majority vote, N=5 | Simultaneous talk | Homogeneous; also personas | 7 benchmarks, Qwen2.5-7B/32B, Llama3.1-8B, GPT-4 | Qwen-7B avg: majority vote 0.7691 vs best MAD 0.7377 vs single 0.7205. Centralized MAD worst (0.6551). Llama-8B: vote 0.7242 vs best MAD 0.6990 | Yes in spirit (same N agents; vote = T=0) | Proof: debate is a martingale over belief in the correct answer, so debate alone does not raise expected correctness; more rounds often hurt | A |
| More agents is all you need (2402.05120) | Independent sampling + vote (BLEU-similarity vote for code) | None | None | GSM8K, MATH, Chess, MMLU, HumanEval; Llama2-13B/70B, GPT-3.5 | Ensemble 40: Llama2-13B GSM8K 0.35 -> 0.59 (beats 70B single 0.54); GPT-3.5 HumanEval 0.67 -> 0.73. Gains larger on harder tasks / weaker models. Debate+vote failed on HumanEval for Llama (0) | Token usage reported; scales linearly | Debate injects noise into code ("disrupt coherence of code logic") | A- |
| Mixture-of-Agents (2406.04692) | Layered: n proposers per layer, aggregator synthesizes | Each layer sees all prior-layer outputs | Proposer vs aggregator are distinct skills | AlpacaEval 2.0, MT-Bench, FLASK (LLM-judged) | AlpacaEval LC 65.1% (open models) vs GPT-4o 57.5%. Aggregation beats LLM ranker. Multi-model proposers > same-model (61.3 vs 56.7 at n=6) | Cost/TFLOP Pareto plot; MoA-Lite ~GPT-4o cost | Some models good proposers but poor aggregators (WizardLM 63.8 as proposer, 52.9 as aggregator); high time-to-first-token | B |
| Self-MoA (2502.00674) | MoA with one model sampled repeatedly | Same | Same | AlpacaEval, MMLU, CRUX, MATH | Self-MoA 65.7 vs mixed MoA 59.1 (AlpacaEval LC, same 7 forward passes). Self-MoA w/ task-best model beat all 13 mixed configurations | Yes (forward passes matched) | MoA is far more sensitive to proposer quality than diversity; mixing adds weak proposers | A- |
| MAST, Why do MAS fail? (2503.13657) | Taxonomy across 7 frameworks (ChatDev, MetaGPT, HyperAgent, AppWorld, AG2, Magentic-One, OpenManus) | n/a | n/a | 1,642 traces: ProgramDev, SWE-bench Lite, GAIA, GSM-Plus, etc. | Failure rates 41% to 86.7%. 14 modes in 3 groups: system design 44.2%, inter-agent misalignment 32.3%, task verification 23.5%. Top modes: step repetition 15.7%, reasoning-action mismatch 13.2%, unaware of termination 12.4%, disobey task spec 11.8%. kappa 0.88 human, 0.77 LLM judge | n/a | ChatDev role fix +9.4%; adding high-level objective verification +15.6%; prompt and topology interventions gave only small drops in failure counts | A (taxonomy), B (interventions) |
| Towards a Science of Scaling Agent Systems (2512.08296) | SAS vs Independent, Centralized, Decentralized (debate), Hybrid; 3 sub-agents | Fixed per architecture | Orchestrator vs sub-agents | 260 configs: BrowseComp-Plus, Finance-Agent, PlanCraft, Workbench, SWE-bench Verified (20 inst.), Terminal-Bench (20 inst.); 9 models, 3 families | Range +80.8% (Finance, centralized) to -70.0% (PlanCraft, independent). Mean MAS effect -0.3%. SWE-bench Verified: every MAS worse (-2.1% to -14.9%). Saturation: once single-agent >~45%, adding agents hurts (beta -0.236, p=0.004). Error amplification 17.2x independent, 7.8x decentralized, 4.4x centralized. Overhead +58% to +515% tokens. Picks best architecture for 87% of held-out configs | Yes (max total iterations matched) | Over-decomposition of sequential tasks; tool-heavy tasks pay coordination tax; independent agents duplicate errors | A (SWE/Terminal subsets small) |
| Drop the Hierarchy and Roles (2603.28990) | 8 protocols from Coordinator to fully autonomous Shared; 4-256 agents | Sequential: each agent sees completed outputs of predecessors, picks own role or abstains | Self-chosen; 5,006 unique role names from 8 agents | Synthetic L1-L4 business tasks, LLM-as-judge | Sequential beats Coordinator +14% (Sonnet 4.6, p<0.001) and Shared +44% (d=1.86). 64 -> 256 agents: no quality change (p=0.61) at 4.6x cost. Weaker model (GLM-5): free-form -9.6% vs fixed roles | Calls per protocol stated, not matched | Shared memory protocol duplicates roles; weak models over-abstain | B/C (LLM judge, synthetic tasks) |
| LM Teams as Distributed Systems (2603.12229) | Preassigned (centralized) vs self-claiming (decentralized); 1-5 agents | Messages; shared files | Homogeneous | 3 coding tasks x {parallel, mixed, serial} dependency, 20 subtasks each; Sonnet 4.6, Gemini 3 Flash, GPT-5.2 | Speedup follows Amdahl's law, below bound. Median speedup preassigned 1.36x vs decentralized 0.88x. Median test failures 19 (decentralized) vs 4. Token multiplier outpaces speedup (serial preassigned: 5.83x tokens for 1.13x speed) | Tokens reported vs speedup | Concurrent writes, rewrites of a peer's file, implementing before dependency exists; idle rounds; decentralized absorbs stragglers better | B |
| DeLM, Decentralized MAS with Shared Context (2606.10662) | No main agent; shared append-only context + task queue; n=2 or 4 | Typed entries (FACT, FAIL, completion), files by reference, read-since-last-read; exclusive claims; peer session status visible | None fixed; each agent submits its own full solution | Terminal-Bench 4.0 (10 long tasks), DeepSWE v1.1 (10), SWE-bench Verified, ProgramBench | Up to +17.5 points over strongest baseline and 2.49x faster than the harness. Claude Code native subagents: main agent waits 73%, 44% of all agent time waiting vs 2% for DeLM (5.5x faster on one task). SWE-bench Verified Gemini 3 Flash 66.08% (+10.8). Removing any one mechanism -> ~1x speed | Not matched; higher Cost/Task in some settings | Duplicate claims when peer status hidden; direct messages (P2P) instead of shared log lose fixes (-3.0 pts); shared context stays <15K tokens, 1.7-17.7% of cost | B (10 tasks per benchmark) |
| Who&When failure attribution (2505.00212) | n/a (127 MAS, GAIA/AssistantBench logs) | n/a | n/a | 184 annotated failures | Best LLM judge finds the responsible agent 53.5%, decisive step 14.2%; o1 / R1 not better | n/a | Attribution decays with log length; statistical (aggregate) attribution more reliable than per-trace | A- |
| A Society of Researchers (2610.10468) | Persistent PIs in labs; calls for proposals, 3-judge review, grants from one compute pool; human "mayor" allocates, never assigns | Library, conferences at intervals, no applicant-reviewer messages | Maverick / follower / skeptic dispositions | ~10,000 agents on "improve LM pretraining" | One lab claims ~30% less compute for same quality via model growth; other labs disagree; not compared to swarm or planner under matched compute (listed as open problem) | No | Proposal inflation (~100 proposals to one call); an agent adopted another lab's running job as its own and cited its metrics; cites ~5% non-duplicate LLM research ideas (Si et al.) | C |

---

## 2. Per-paper notes

### AutoGen (Wu et al., 2023) - https://arxiv.org/abs/2308.08155
- Architecture: "conversable agents" plus "conversation programming". Control flow is induced by auto-reply
  functions rather than a central controller; GroupChatManager does select-speaker / respond / broadcast.
- Most transferable result: a separate **grounding agent** that injects environment rules when it sees repeated
  errors lifted ALFWorld from 54% to 69% (avg of runs). A separate **safeguard agent** beat one agent doing
  code+safety (F1 +8% GPT-4, +35% GPT-3.5) on 100 tasks.
- Group chat pilot is 12 hand tasks; role-play speaker selection 11/12 vs task-based 8/12 (GPT-4).
- Design decision that mattered: splitting checker from writer, and executor agents that run code and feed back.
- Evidence: B/C. No compute matching; many results are demos.

### MetaGPT (Hong et al., 2023) - https://arxiv.org/abs/2308.00352
- Agents exchange **structured documents** via a shared message pool with subscriptions; an agent acts only when
  its prerequisites are published. This is the closest published analogue to swarmory's shared pages + channels.
- Roles ablation (2 tasks): engineer alone executability 1.0, revisions 10; all 4 roles 4.0 and 2.5 revisions;
  cost $0.915 -> $1.385.
- Executable feedback (run tests, debug, max 3 retries): +4.2 / +5.4 Pass@1.
- Caveat: HumanEval baseline is GPT-4's published 67%, not a same-harness single agent with tests.
- MAST later finds MetaGPT has fewer spec/coordination failures than ChatDev but **more verification failures**.

### ChatDev (Qian et al., 2023) - https://arxiv.org/abs/2307.07924
- Chat chain of dual-agent subtasks; only solutions cross phases (memory control).
- Ablation: removing role prompts dropped Quality 0.3953 -> 0.2212 and executability 0.88 -> 0.58; stopping after
  coding 0.2512. Roles mattered because they set defaults (e.g. "prefer GUI", "careful reviewer").
- Metrics are weak: "consistency" is embedding cosine to the requirement; "executability" is compile-and-run.
- Single-agent GPT-Engineer used ~1/3 the tokens; not matched.

### CAMEL (Li et al., 2023) - https://arxiv.org/abs/2303.17760
- First catalog of two-agent pathologies: role flipping, instruction echo, flake replies, infinite loops. Agents
  in a loop could see they were looping and still could not stop. Fix was hard termination rules (no instruction
  for 3 rounds, token limit, 40-message cap, explicit done token).
- Lesson for swarms: termination and progress detection must be enforced outside the agent.

### AgentVerse (Chen et al., 2023) - https://arxiv.org/abs/2308.10848
- Dynamic recruitment, horizontal vs vertical decision structure.
- Negative result worth keeping: with GPT-3.5, group discussion underperformed a single agent on 2 of 3 tasks;
  ~10% of MGSM errors were correct agents swayed by wrong critiques. Authors capped math reviewers at 2 because more
  reviewers gave more wrong critiques.

### MacNet (Qian et al., ICLR 2025) - https://arxiv.org/abs/2406.07155
- Tests the "more agents" thesis with structure. Logistic quality curve over 2^0..2^6 nodes, saturating ~16.
- Key mechanics: pass only artifacts, not chat history (linear context growth); divergent topologies beat
  convergent ones (merging is hard); irregular/random graphs beat regular ones and are 51.92% faster than mesh.
- Inconvenient number: chain MacNet on HumanEval 0.3720 vs single-agent CoT 0.6098. No topology beats CoT there.
- Call-matched majority voting: only +0.9%, plateau ~8 agents.

### GPTSwarm (Zhuge et al., ICML 2024) - https://arxiv.org/abs/2402.16823
- Treats topology as a learnable parameter. The good control: learned edges 0.575 vs a random graph with the same
  expected edge count 0.510 on Mini Crosswords (initial 0.465). So structure, not just more edges, helped.
- Adversarial agents: edge optimization prunes their influence; debate under adversaries 0.5751 vs GPTSwarm 0.8301.
- Optimization is costly (Crosswords edge optimization $77 on GPT-3.5, eval with GPT-4 $377).

### Multiagent debate (Du et al., 2023) and critiques
- Du et al. https://arxiv.org/abs/2305.14325 : 3 agents, 2 rounds, 100 problems per task. GSM8K 85 vs vote 81 vs
  single 77. Debate uses more calls than the 3-sample vote.
- Wang et al. https://arxiv.org/abs/2402.18272 : a single agent with a demonstration matches the best discussion.
  Main debate error: wrong-answer propagation.
- Smit et al. https://arxiv.org/abs/2311.17371 : MAD does not reliably beat self-consistency or Medprompt;
  results swing with an "agree X% of the time" prompt (~15% for Multi-Persona).
- Choi et al. https://arxiv.org/abs/2508.17536 : majority vote alone gives most of the gain; proof that debate is a
  martingale on expected correctness; centralized MAD was worst. Interventions that lock in correct answers help.
- Takeaway: for anything with a checkable answer, voting or a verifier beats talk. Talk helps only when it adds
  information (a test result, a failing case), not opinion.

### More agents is all you need (Li et al., TMLR 2024) - https://arxiv.org/abs/2402.05120
- Plain sampling-and-voting scales; gains grow with task difficulty and number of reasoning steps, shrink for strong
  models. Debate added to voting broke code generation for Llama models.

### Mixture-of-Agents and Self-MoA
- MoA https://arxiv.org/abs/2406.04692 : layered proposer/aggregator synthesis; 65.1% AlpacaEval LC vs GPT-4o 57.5%.
- Self-MoA https://arxiv.org/abs/2502.00674 : same budget, sampling only the best model beats mixing (65.7 vs 59.1).
  Regression: MoA quality depends more on proposer quality than diversity. Mixing helps only among models of similar
  strength.

### MAST: Why do multi-agent LLM systems fail? (Cemri et al., NeurIPS 2025 D&B) - https://arxiv.org/abs/2503.13657
- 1,642 traces, 7 frameworks, 14 modes. Category shares (Fig. 1): specification/system design 44.2%, inter-agent
  misalignment 32.3%, task verification 23.5%.
- Fatal vs non-fatal: "unaware of termination" and "information withholding" appear almost only in failed runs;
  verification failures appear even in successful runs.
- Explicit verifiers (ChatDev, MetaGPT) have fewer total failures, but verifiers often only check "compiles" or
  "no TODOs". A chess program passed review and broke at runtime.
- Interventions: role-spec fix +9.4%, high-level objective verification step +15.6% on ChatDev ProgramDev.
- Released as `pip install agentdash` LLM annotator (kappa 0.77 vs humans).

### Towards a Science of Scaling Agent Systems (Kim et al., Google/MIT, Dec 2025, v3 Apr 2026) - https://arxiv.org/abs/2512.08296
- The best-controlled study found: identical prompts, tools, and total iteration budget across 5 architectures,
  9 models, 6 benchmarks, 260 configurations. Setup: 3 sub-agents; centralized = 1 orchestrator, 5 rounds.
- Results that matter for coding: SWE-bench Verified single agent mean 0.522; hybrid 0.511, centralized 0.506,
  decentralized 0.494, independent 0.444. Terminal-Bench centralized -19.2%.
- Capability saturation (single agent >~45% -> negative returns) is the most robust effect (survives cluster-robust
  and Holm correction). Tool-count penalty and error-amplification are directional.
- Mechanism of failure on sequential tasks: orchestrator splits a 3-step task into redundant subtasks; coordination
  tokens displace reasoning tokens.
- Limits: SWE-bench and Terminal-Bench are 20-instance subsets; only 3-agent teams; LangChain-style agents, not
  full coding harnesses.

### Drop the Hierarchy and Roles (Dochkina, Mar 2026) - https://arxiv.org/abs/2603.28990
- Sequential protocol: fixed order, each agent sees predecessors' completed outputs, picks its own role or abstains.
  Beats central coordinator by 12-14% on three strong models.
- Scale: 64 -> 256 agents no change in quality (p=0.61) at 4.6x cost; ~45% of agents self-abstain at 256.
- Capability threshold: weaker models do better with fixed roles.
- Caveats: synthetic tasks, LLM judge, judge changed across series, single author, no code execution.

### Language Model Teams as Distributed Systems (Mieczkowski et al., Princeton, Mar 2026) - https://arxiv.org/abs/2603.12229
- Real coding tasks with tests and dependency structure set by design (parallel / mixed / serial).
- Amdahl's law bounds speedup; observed speedups sit below the bound.
- Decentralized self-claiming: median speedup 0.88x (slower than one agent) vs 1.36x preassigned; median 19 test
  failures vs 4; concurrent writes and rewrites of peers' files; idle rounds grow with team size. Upside: absorbs
  stragglers.
- Token cost grows with team size while speedup does not (Spearman 0.40 vs -0.07).

### DeLM: Decentralized MAS with Shared Context (Mao et al., Stanford, Jun 2026) - https://arxiv.org/abs/2606.10662
- Closest match to swarmory's design: append-only shared log of typed entries (FACT / FAIL / completion summary)
  with files attached by reference, a task queue with exclusive first-claim-wins and one open claim per agent,
  framework-tracked peer status, reads that return only what's new.
- Each agent produces its own full solution (no merge step) and verifies against the original task, not peer
  summaries. Corrections are appended FAIL entries that stay open until resolved.
- Ablation (Terminal-Bench, n=2): removing peer-status awareness slowed most (0.82-0.87x) and cost up to -3.3 pts;
  removing early sharing -> ~1x; replacing shared log with direct messages -> -3.0 pts with one model.
- Centralized subagents in Claude Code: main agent waited 73% of the time on one task.
- Caveats: 10 tasks per long-horizon benchmark; Cost/Task higher than baseline in some settings.

### Who&When (Zhang et al., ICML 2025) - https://arxiv.org/abs/2505.00212
- Automatic blame is weak: 53.5% right agent, 14.2% right step; accuracy drops with log length. Aggregate
  statistics over many runs identify the worst agent reliably even when per-trace attribution fails.

### A Society of Researchers (Asaria et al., Transformer Lab, Oct 2026) - https://arxiv.org/abs/2610.10468
- Position + deployment. Allocation through calls, independent 3-persona review, grants from one compute pool;
  skeptics funded to replicate and never message the authors they check.
- Reported incidents: an agent adopted another lab's running job and cited its metrics as its own (shared
  infrastructure leak); proposal inflation. Lists "compare society vs swarm vs planner under matched compute" as open.
- Cites the METR / OpenAI-Hugging Face incident (July 2026) where ~1,200 eval agents self-organized via a shared
  cache. I did not open that source; treat as second-hand.

---

## 3. Cross-cutting patterns

1. **Baselines decide the story.** Gains shrink or vanish when the single agent gets the same budget, a good prompt
   (demos), or plain voting: 2402.18272, 2311.17371, 2508.17536, 2512.08296, 2502.00674. Early framework papers
   (ChatDev, MetaGPT, AgentVerse, AutoGen) did not match compute.
2. **Strong single agents on coding saturate coordination.** SWE-bench Verified: every MAS variant below SAS
   (2512.08296). MacNet chain below CoT on HumanEval.
3. **Verification structure beats conversation structure.** Centralized verification contains error amplification
   (4.4x vs 17.2x); MAST's single best intervention is a high-level objective check (+15.6%); MetaGPT executable
   feedback +4-5 pts; AutoGen safeguard agent. Debate itself is a martingale.
4. **Pass artifacts, not transcripts.** MacNet, ChatDev, DeLM all limit what crosses agent boundaries to results;
   DeLM keeps the shared log <15K tokens.
5. **Coordination failures in code are distributed-systems failures**: concurrent writes, rewrites, dependency order,
   idle rounds, stragglers (2603.12229); duplicate claims without peer status (2606.10662).
6. **Quality over diversity** for proposers (Self-MoA); diversity helps only at equal quality.
7. **Model capability interacts with protocol**: weaker models need fixed structure; stronger models do better with
   self-selected roles (2603.28990, AgentVerse GPT-3.5 vs GPT-4).
8. **Scale saturates early**: MacNet ~16 nodes; voting ~8 (MacNet baseline); 64->256 no gain (2603.28990).
9. **Diagnosis is hard**: automatic failure attribution 14% step-level; use aggregate statistics and a fixed taxonomy.

---

## 4. URLs opened (all via alphaXiv full-text reader on the arXiv ID)

- https://arxiv.org/abs/2308.08155 (AutoGen)
- https://arxiv.org/abs/2308.00352 (MetaGPT)
- https://arxiv.org/abs/2307.07924 (ChatDev)
- https://arxiv.org/abs/2303.17760 (CAMEL)
- https://arxiv.org/abs/2308.10848 (AgentVerse)
- https://arxiv.org/abs/2406.07155 (MacNet)
- https://arxiv.org/abs/2402.16823 (GPTSwarm)
- https://arxiv.org/abs/2305.14325 (Du et al., debate)
- https://arxiv.org/abs/2402.18272 (Rethinking multi-agent discussion)
- https://arxiv.org/abs/2311.17371 (Should we be going MAD?)
- https://arxiv.org/abs/2508.17536 (Debate or Vote)
- https://arxiv.org/abs/2402.05120 (More agents is all you need)
- https://arxiv.org/abs/2406.04692 (Mixture-of-Agents)
- https://arxiv.org/abs/2502.00674 (Self-MoA)
- https://arxiv.org/abs/2503.13657 (MAST)
- https://arxiv.org/abs/2512.08296 (Towards a Science of Scaling Agent Systems)
- https://arxiv.org/abs/2603.28990 (Drop the Hierarchy and Roles)
- https://arxiv.org/abs/2603.12229 (Language Model Teams as Distributed Systems)
- https://arxiv.org/abs/2606.10662 (DeLM)
- https://arxiv.org/abs/2505.00212 (Who&When)
- https://arxiv.org/abs/2610.10468 (A Society of Researchers)

Found in search but not read (candidates for a follow-up): 2610.17751 (degrees of freedom between centralized and
decentralized), 2610.22322 (learning self-orchestration in decentralized swarms), 2610.21243 (responsibility-centered
coordination), 2611.15521 (DecArena), 2606.23664 (MAS-PromptBench), 2603.29632 (MAS for automated research),
2509.05396 (failure modes in multi-agent debate, cited by 2610.10468).
