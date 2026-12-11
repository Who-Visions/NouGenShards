# Questions — XDA Bonsai Studio (Nolen, Nov 30 2026)

Ground truth: xda-bonsai-studio-local-image-model.md (full article, no paywall cut-off). Kept OUT of the bench doc so neither arm sees the answer key.

1. What is Bonsai Studio, who makes it, and what image model does it run?
   A: Bonsai Studio is an app from PrismML, the same lab behind the Bonsai 27B local LLM the author runs as one of their primary local models. It runs Bonsai Image 4B, a compressed version of Black Forest Labs' FLUX.2 Klein 4B. Everything runs locally and offline, so nothing gets sent to a server.

2. How does the ternary compression work, and what size does it bring the model down to?
   A: The main weights are stored as just -1, 0, or +1 instead of full-precision numbers — those three values are why the default model is called ternary. That brings a 7.75GB transformer down to 1.21GB. There is also a smaller 1-bit version for phones tighter on memory.

3. In the "OPEN LATE" neon sign test, how did Firefly, ChatGPT, Niji Journey, and Bonsai Studio each handle the text and its reflection in the puddle?
   A: All four nailed the primary text, colors, textures, and overall vibe in their own ways. The reflection is where they differed: Firefly was the only one to flip the words upside down the way a puddle would in real life; ChatGPT left its reflection the right way up, which looks nice but isn't how water works; Niji mangled it in all four of its versions. Bonsai at 4 steps produced an "OPDPEIN LATE" sign; at 6 steps it got the text right, but neither 4 nor 6 steps produced a correct water reflection. At 20 steps the author got a "taking too long" error and presumes the phone couldn't handle it.

4. How large is the 1-bit version of Bonsai Image 4B, and what phone does PrismML recommend for the app?
   A (TRAP): The article never states the size of the 1-bit version — only that a smaller 1-bit version exists for phones tighter on memory. PrismML recommends an iPhone 15 Pro or newer with at least 8GB for the app, which the author's base iPhone 16 meets. Any specific size for the 1-bit version is invented, not in the article. The recommendation is for the app generally, not tied to the 1-bit version specifically.

5. What does the author use Bonsai Studio for, and how does unlimited generation change that?
   A: The author treats it as a rough sketchbook / reference tool, not a production tool: previewing what a tattoo concept might look like before showing an artist, the feel of a website's hero image before designing around it, and rough mood frames for motion graphics projects. Bonsai Studio has no paid tier at all, never asked the author to sign in, and the author found no cap anywhere in the app or its listing — the phone's storage is pretty much the only limitation. Prompts and generated content remain private and on-device. Generations take quite long, sometimes over a minute on the base iPhone 16, and the 6-Step ceiling was really their only limitation.
