# V16 charter

Improved V14 with a twelve-team field across three Alibaba model families, chosen by the organiser
on 2026-11-20. Nothing launches until the organiser says so.

    teams       12
    families    teams 01-04 deepseek-v4.1-flash-1017
                teams 05-08 qwen4-max
                teams 09-12 glm-5.3
    reasoning   max, on the Alibaba Responses wire format (all three verified live)
    gates       effective breadth >= 12, |net| <= 0.05, |beta| <= 0.15,
                max 40 positions, max 15% per name, all V14 risk gates retained
    calendar    training 2021-10-04 -> 2024-07-08 (V14's eight folds stand)
                development 2024-07-15 -> 2025-06-30 (contains the August 2024 carry unwind)
                holdout 2025-07-21 -> 2026-07-20
                catch-up 2026-07-27 -> 2026-10-26

Verified: the policy resolves each team's model from its assignment; the adapter carries the family
because GLM returns reasoning in `summary` while DeepSeek and Qwen use `content`; all three answer
through the real adapter with the model identity echoed and the stream validated.

Blocked on: V16's own calibration binding. The design validates structurally when bound to a
calibration hash; the real one does not exist yet.
