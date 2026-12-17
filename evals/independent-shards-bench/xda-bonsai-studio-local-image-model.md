# I replaced Firefly, ChatGPT, and Midjourney with an image model that runs on my phone, and it never hits a limit | by Nolen | XDA

Published Nov 30, 2026.
Source: https://www.xda-developers.com/replaced-firefly-chatgpt-midjourney-with-local-image-model-on-phone/

Paying for AI images is now its own budgeting exercise because most of the big generators meter free users by the day or nudge them toward a subscription once a trial runs out, with some not even offering a free trial at all. The author dabbled with Firefly and Midjourney, but generated images don't really have a place in their workflow other than helping envision parts of a project they can't do themselves. So they were never going to pay for an AI image tool.

The problem: on the rare occasion they need an image model, the flagships are heavily capped, and the local ones are a pain to set up. The free and easy way is an app called Bonsai Studio, from the same lab that made one of their favorite local LLMs at the moment, Bonsai 27B. They can't see themself ever reaching for ChatGPT, Midjourney, Adobe Firefly, or struggling with ComfyUI again.

## Meet Bonsai Studio

Bonsai Studio comes from PrismML, the same lab behind the Bonsai 27B model the author runs as one of their primary local models. The company's philosophy is getting capable models to run on hardware people already own, doing a lot for local AI accessibility.

The app runs Bonsai Image 4B, a compressed version of Black Forest Labs' FLUX.2 Klein 4B with its main weights stored as just -1, 0, or +1 instead of full-precision numbers. Those three values are why the default model is called ternary, and they're how a 7.75GB transformer comes down to 1.21GB. There's also a smaller 1-bit version for phones tighter on memory, though PrismML recommends an iPhone 15 Pro or newer with at least 8GB for the app, which the author's base iPhone 16 meets. Everything runs locally and offline, so nothing gets sent to a server.

There isn't much to the app: type a prompt, tap Generate, and the image populates in the library with its seed and generation time attached. The seed is the random starting point, so the same seed and prompt give the same image back, while a new one gives a fresh take. There's also a Steps setting, which determines how many passes the model makes refining the image — more passes add more detail but you wait longer.

This is a long way from how the author tried to generate images locally on PC. ComfyUI kept throwing node errors until they gave up and stuck to Upscayl just for AI upscaling, which is mostly what they needed at the time. So they assumed generating images locally would always require fiddling. But all Bonsai Studio needs is an App Store download and a model download in the app, and you're set.

## How Bonsai Studio holds up against the flagships

Text is where small image models usually struggle, and PrismML's own model card flags small text as something to check, so the author tested it. Same prompt to Firefly, ChatGPT, and Niji Journey (Midjourney built it with Spellbrush, and it serves as the Midjourney mobile app). The prompt asked for a neon sign reading "OPEN LATE" reflected in a rain puddle at night, testing exact text, mirrored text in a reflection, and glowing light against a dark scene.

All four nailed the primary text, colors, textures, and overall vibe in their own ways, but the text in the water reflection is where there was a noticeable difference. Firefly was the only one to flip the words upside down the way a puddle would in real life. ChatGPT left its reflection the right way up, which looks nice but isn't how water works, and Niji mangled it in all four of its versions.

On Bonsai's first try the author kept Steps at 4, and it gave an "OPDPEIN LATE" sign. Turning steps up to 6 made it get the text right. But neither 4 nor 6 steps got a correct water reflection with the sign. They tried 20 steps but presume the phone couldn't handle it because they got a "taking too long" error. Successful generations also took quite long, sometimes over one minute.

What it did get right was text without the reflection at a higher Steps setting, and it nailed the lighting and color. The neon bleeds onto the wet asphalt the way it would on a real street, and the road has proper grain, so at a glance it passes for a photo. This is the type of generated image they'd happily use as a reference in a visual project.

## Unlimited generation changes how they use it

Generated images aren't really the author's thing, until they need reference materials or examples for a project and can't find anything that quite reflects their vision. That's where Bonsai Studio comes in. Both Firefly and Niji have counters tracking usage on the free tier; ChatGPT is a little more lax on free usage but still not enough for an afternoon of visual brainstorming.

Bonsai Studio has no paid tier at all and never asked the author to sign in, and they haven't found a cap anywhere in the app or its listing, which leaves pretty much the phone's storage as the only limitation. That changes what they reach for it for. A finished image is rarely what they're after — usually they want to see an idea quickly, for example what a tattoo concept might look like before showing an artist, or the feel of a website's hero image before designing around it. They've also been using it for rough mood frames for motion graphics projects. Not only is there no countdown on usage, but the prompts and generated content remain private and on-device.

Free and offline works better for most of their ideas. Phones have been picking up jobs that used to need a desktop for years, and image generation looks like the next one, even if a base iPhone 16 needs over a minute per image. The author treats Bonsai Studio as more of a rough sketchbook than a true production tool, which is exactly what they used image models for in the first place. A newer phone might get past that 6-Step ceiling, which was really their only limitation.

App listing: Bonsai Studio by PrismML. Description: "A free image sketchbook on my phone."
