# Sprint 3 Report (November 5 – December 5, 2026)

## YouTube link of Sprint 3 Video (Make this video unlisted)
To be finished.

## What's New (User Facing)
 * **Trained cost estimates:** every claim now gets a cost range (low / median / high, covering about 80% of final costs), an average (expected) cost for reserving, and the chance that it closes at $0, as medical only, or with time loss. This replaces the Sprint 2 lookup tables.
 * **Trained complexity score:** every claim gets a 0–100 score built from four factors: time loss, heavy medical, long duration, and escalation (legal, vocational rehab, permanent impairment or an independent medical exam). Each factor shows its own chance and a plain-language reason, for example "Escalation: 5% chance (above 92% of claims at day 90)". Scores are ranked against claims of the same age, so 50 means typical for a claim that old.
 * **Estimates over a claim's life:** claim detail shows both estimates at intake and at days 30, 90, 180 and 365. For closed claims it also shows the final cost and which complexity factors actually happened.
 * **Cost and complexity stay separate:** they come from independent models and are never combined. Examiner activity (diary-task counts) is never an input.
 * **Model Settings** shows each model's validation results, and the weight sliders are named after the complexity factors. Changing the weights recalculates complexity only, never cost.
 * **Cost & Risk Insights** adds an expected-cost total for reserves.
 * **Accident description** shown on claim detail, with an option to hide it when sharing your screen.
 * **Removed the 0–100 confidence number:** it was not a real probability. Until a validated method is chosen, the 80% cost range is the statement of uncertainty.
 * **Weights Save no longer blocks the page:** the recalculation runs in the background and shows its progress.
 * **Standalone model demo:** a local page that trains both models on claims injured before 2024, shows their accuracy on 2024 claims, follows any held-out claim over time, and lets you try a made-up claim.
 * **One-step setup on Windows:** `setup.ps1` prepares a new machine, and `run-dashboard.ps1` and `run-model-demo.ps1` start everything with one command.

## Work Summary (Developer Facing)
With the sanitized extract finally in hand (about 10,400 claims, 7,872 of them closed with a known final cost), Sprint 3 turned the lookup-table demo into a system driven by trained models on a production-style database. We started with evaluation rather than models: time-based tests (train on claims injured before a year, test on that year's closed claims, for 2023–2025), five snapshot days that use only what was known by each day, automated no-leak tests, and fair baselines. That groundwork changed our conclusions more than any model did. It showed that the lookup tables' apparent lead at intake came entirely from Loss Type, which almost exactly encodes whether time loss is paid, and that bias should be measured on the average cost, not the median. We then ran more than 70 cost experiments in five phases, keeping a change only if it helped across all three test years without hurting bias or range coverage. The design's Industry-BERT approach worked, but gradient-boosted trees with a three-part target ($0 / medical only / time loss) and the description compressed into 20 topic numbers and 16 BERT numbers did better. Fine-tuning BERT and labelling descriptions with a local language model were dropped as too slow or too memory-hungry for a laptop. The complexity design also had to change once we counted what the data can label: litigation and the other planned factors are too rare or missing, so we pooled them into one escalation factor and trained one classifier per factor and snapshot day. Our first 0–100 scale put 58% of open claims at 75 or above; ranking each claim against claims of the same age fixed this. Brian Leung built the two models and the standalone model demo. Kevin Herrera built the data cleaning and the move to PostgreSQL. Both models sit behind swappable interfaces with a retrain command that validates before going live. On the infrastructure side we moved from SQLite to PostgreSQL 17 in Docker with Alembic migrations, least-privilege roles, append-only estimate history enforced by triggers, backups, and a job queue so no request waits on a model. We also added continuous integration. Our main lessons: get the data and the leak checks right before tuning models, check results year by year, and test a score's scale with the people who will read it.

## Unfinished Work
* **AWS access** ([#2](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/2)) has still not been granted. Everything runs locally, and fine-tuning and language-model labelling, which need cloud hardware, are parked ([#28](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/28)).
* **Confidence measure (FR-6):** the placeholder was removed, and a validated replacement still has to be chosen ([#23](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/23)).
* **Penser approvals:** we still need Penser to confirm when Loss Type is recorded, and to approve the complexity weights, heavy-medical threshold, inflation rate and workload thresholds ([#22](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/22)).
* **Not started this sprint:** examiner review of complexity scores ([#24](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/24)), a fuller bias review ([#26](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/26)), and explanations for individual cost estimates ([#27](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/27)).

All of these are in the Sprint 4 milestone on the [Kanban board](https://github.com/users/BrianLeung30/projects/2).

## Completed Issues/User Stories
Here are links to the issues that we completed in this sprint. Development happens in Penser's private repository, and Penser lets us copy the code into this repository for class assignments. This sprint had three pull requests there, which can't be linked from here:

 * Move to PostgreSQL ([#17](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/17), Kevin Herrera). Before and after video: to be finished.
 * Cost model ([#14](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/14), Brian Leung). Before and after video: to be finished.
 * Complexity model ([#15](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/15), Brian Leung). Before and after video: to be finished.

Each issue has a story-point label, and assigned issues have a comment giving each member's points.


 * [#6 Select Model Architecture](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/6)
 * [#7 Create Demo UI](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/7)
 * [#8 Receive Dataset](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/8) (all of the data has been received)
 * [#9 Clean Data](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/9)
 * [#10 Exploratory Data Analysis](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/10)
 * [#11 Train Baseline Model](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/11)
 * [#14 Cost estimation model (trained, validated)](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/14)
 * [#15 Complexity model (four factors, 0-100 score)](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/15)
 * [#16 Plug trained models into the dashboard](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/16)
 * [#17 Move database to PostgreSQL](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/17)
 * [#18 Background job queue and workers](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/18)
 * [#19 Continuous integration](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/19)
 * [#20 Standalone model demo and Windows setup scripts](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/20)
 * [#21 Model documentation](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/21)

Closed as not planned: [#12 Generate Training Labels](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/12). The complexity model learns from outcomes recorded in the extract instead of Claude-generated labels.

 ## Incomplete Issues/User Stories
 Here are links to issues we worked on but did not complete in this sprint:

 * [#2 Set up AWS account](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/2): We are still waiting for AWS access to be approved, so all work stayed on local hardware.
 * [#22 Confirm Loss Type timing and placeholder settings with Penser](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/22): These questions came out of this sprint's experiments and need Penser's answer.
 * [#23 Choose a validated confidence measure (FR-6)](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/23): We removed the placeholder confidence because it wasn't a real probability, and choosing a validated method was out of scope this sprint.
 * [#24 Examiner review of complexity scores](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/24): This needs examiners' time, and the complexity model only became ready at the end of the sprint.
 * [#26 Complexity bias review](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/26): Validation found a few loss-cause groups that are over-predicted, and there was no time left to review them fully.
 * [#27 Explain individual cost estimates](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/27): We chose to get the cost model accurate and validated before explaining individual estimates.
 * [#28 Cloud plan for retraining and larger language models (AWS)](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/issues/28): Fine-tuning and language-model labelling ran out of time or memory on a laptop and need approved cloud hardware.

## Code Files for Review
Please review the following code files, which were actively developed during this sprint, for quality:
 * [Code/models/cost_estimators/payout_mixture.py](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/blob/main/Code/models/cost_estimators/payout_mixture.py): the three-part cost model as used by the dashboard
 * [Code/models/complexity_estimators/risk_factors.py](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/blob/main/Code/models/complexity_estimators/risk_factors.py): the four-factor complexity model as used by the dashboard
 * [Code/models/expected-payout-model/cost_model.py](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/blob/main/Code/models/expected-payout-model/cost_model.py): cost model training and evaluation
 * [Code/models/complexity-model/complexity_model.py](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/blob/main/Code/models/complexity-model/complexity_model.py): complexity model training
 * [Code/backend/jobs.py](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/blob/main/Code/backend/jobs.py) and [Code/backend/worker.py](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/blob/main/Code/backend/worker.py): the job queue and workers
 * [Code/backend/db.py](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/blob/main/Code/backend/db.py) and [Code/backend/migrations/versions/0001_initial_schema.py](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/blob/main/Code/backend/migrations/versions/0001_initial_schema.py): the PostgreSQL schema, roles and append-only triggers
 * [Code/web/src/pages/ClaimDetailPage.tsx](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/blob/main/Code/web/src/pages/ClaimDetailPage.tsx): claim detail showing both estimates over time
 * [Code/scripts/setup.ps1](https://github.com/BrianLeung30/Claim-Complexity-Algorithm-AI-assisted-scoring-for-worker-compensation-claim/blob/main/Code/scripts/setup.ps1): one-step Windows setup

## Retrospective Summary
Here's what went well:
  * **Real models on real data.** Both the cost model and the complexity model beat the lookup tables on every test year. At intake, the cost model's typical miss is 176% against 193% for the lookup tables, and the complexity factors rank claims at AUC 0.70–0.78 against 0.60–0.65.
  * **Honest validation.** Time-based tests, no-leak tests and fair baselines caught misleading results (Loss Type at intake, bias measured on the median) before we built on them.
  * **Disciplined experiments.** Each of the more than 70 cost experiments was kept only if it helped across all three test years, and every one is recorded in the experiment log.
  * **The Sprint 2 interface design paid off.** The trained models dropped in behind the same interfaces, and switching back to the lookup tables is one line of config.
  * **Production-style infrastructure.** PostgreSQL, migrations, least-privilege roles, append-only history, background jobs and CI are in place, and setup on a fresh Windows machine takes one command.
  * **Project rules held.** Cost and complexity stay separate, examiner activity is never an input (the score's correlation with diary-task counts is 0.03), and all tests use made-up data. At the end of the model work there were 273 Python tests and 103 frontend tests, all passing.

Here's what we'd like to improve:
   * **Escalate blockers sooner.** AWS access has been outstanding for several sprints and still limits what we can build.
   * **Get user feedback earlier.** The first complexity scale flagged most open claims as high. Examiners should see scores before we finalise a design, not after.
   * **Know the hardware limits up front.** Fine-tuning and language-model labelling cost hours before we found they were too slow for a laptop. We should estimate run times before starting heavy experiments.
   * **Keep the board current.** Most Sprint 3 work was tracked on the board only at the end of the sprint, and assignees and story points were added afterwards. Issues should be opened as work starts, with the matching pull request noted on the issue.
   * **Watch out for the young-year effect.** The newest injury years look biased because only their quick, cheap claims have closed so far. Results for recent years need to be read with this in mind.

Here are changes we plan to implement in the next sprint:
   * Meet Penser to confirm when Loss Type is recorded and to approve the placeholder settings (#22).
   * Run an examiner review of complexity scores, comparing about 50 pairs of claims (#24).
   * Choose and validate a confidence measure (#23), and add explanations for individual cost estimates (#27).
   * Do a fuller bias review across loss causes (#26).
   * Follow up on AWS access (#2, #28) with Penser's other contacts, not just one mentor.
   * Open an issue for each task when work starts, with assignees, story points, a milestone and a note of its pull request.
