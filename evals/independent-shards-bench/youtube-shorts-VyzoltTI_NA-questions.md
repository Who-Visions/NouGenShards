# Ground-truth questions — YouTube Short VyzoltTI_NA
# (kept OUT of the bench doc so neither arm can see the answer key)

## Ground-truth questions

1. What model did the researchers use for the self-rewriting experiment, and what was it given to change its own weights?
   Ground truth: the Qwen 3.5 D 27 billion parameter model, given a small Python sandbox where it can look at its own weights and change them, and test itself by answering questions with the old and new weights. Gradients, optimizers, and internet access were switched off.

2. How much did the model's accuracy improve on its own practice task, and on problems it had never seen?
   Ground truth: on its own practice task (3,000 practice math problems) accuracy went from 22.4% to 29.6%; on 490 unseen problems its best edit improved accuracy by 6.6 points.

3. How did the model repair the broken copy of itself, and what was the result?
   Ground truth: a copy had part of one weight matrix filled with random noise, scoring zero on the text benchmark. Without peeking at the original weights, the model found the damaged matrix because one of its weights was about 1,400 times bigger than a typical one, and clipped those extreme values back down. After the fix the broken copy went from 7% to 70% on six benchmarks, about 83% of what the healthy model scores.

4. What is the scale caveat — at what model size does self-improvement appear?
   Ground truth: only the 27 billion model managed to improve itself; the ability to fix itself only shows up once a model gets big enough, and right now that line sits somewhere between 9 billion and 27 billion parameters.

5. What currently limits whether anyone can reproduce these results?
   Ground truth: the authors haven't published any code yet, so nobody can reproduce the results yet; until someone does, it is a promising research result whose reproducibility remains to be seen.
