---
name: nougen-market
description: Use when a page, app screen, store listing, ad, email, launch or offer has to sell - "this doesn't sell", "make people want it", landing page, first screen, onboarding or sign-in screen, headline, button text, copy, conversion, marketing audit, funnel, launch plan, ad copy, email sequence, social posts, competitor comparison, brand voice, client proposal, customer interviews, choosing a channel, A/B test size or result, break-even, cost of a free plan, app store text limits, or whether AI answers mention us. Covers one method for all of them, the market_check.py first-screen checker, market_copy.py for words and length limits, market_numbers.py for the arithmetic, and the rule that every claim needs a source. Does not cover visual tokens (design), site build quality (premium-web) or technical SEO on repos (github-seo).
---

# NouGen Market: show the change, prove the claim, then ask

Adapted from [ai-marketing-claude](https://github.com/zubair-trabzada/ai-marketing-claude) at `e5aa0ea` (MIT, Copyright (c) 2026 Zubair Trabzada): its checklists, copy frameworks and playbooks, rewritten and shortened. The checker and its scoring are new.

The number, copy, interview, channel, AI-answer and campaign parts adapt ideas from four more MIT projects: [adaptico-os](https://github.com/adaptico/adaptico-os) at `7060801` (Copyright (c) 2026 Adaptico), [OpenAdKit](https://github.com/IamRamgarhia/OpenAdKit-Open-Source-AI-Marketing-Tool) at `6428c47` (Copyright (c) 2026 DiceCodes and OpenAdKit contributors), [seo-geo-ai-marketing-kit](https://github.com/mansi-panchal10/seo-geo-ai-marketing-kit) at `81c6837` (Copyright (c) 2026 Mansi Panchal) and [babel-system](https://github.com/desireem-seb/babel-system) at `7c9c82c` (its campaign-builder-public folder carries the MIT license). No code was copied.

## Three rules above everything else

1. **Every claim has a source.** A number, "best", "most popular", a testimonial or a deadline goes in only with the file, page or person it came from. If there is none, cut it. Never write a sample number into real copy.
2. **Judge what you can see.** Pass, fail or unknown, each with evidence. Never a score out of 10 from a feeling, never an estimated conversion rate or revenue lift without the product's own traffic numbers. Published benchmarks vary too much to stand in for them.
3. **No fake pressure.** Countdowns, "3 left" and "12 people viewing" only when they are true and sourced.

## The method

1. **Facts first.** Read the real product: price and free offer from the code or pricing page, what it makes, what it can not do yet, what art exists. Save the claims as `claims.json` (`{"4 free previews a month": "plans.py:10 (12 credits), 3 per fast render"}`).
2. **One sentence.** *For [who] who [problem], this [does what] so they [get what]. Unlike [what they do today], it [difference].* Any blank is the first thing to fix.
3. **Check what is there** with the tool below. Look at the picture yourself: it is most of a first screen.
4. **Rewrite.** Offer three headlines from different angles, pick one and say why. Show before and after side by side.
5. **Check the new one** the same way and report both results.
6. **Name one test** worth running: *if we change X, then Y goes up, because Z*, with the event that measures Y. If that event is not recorded, adding it comes first.

## First screen (web page, app sign-in, store listing)

```
adb shell uiautomator dump /sdcard/w.xml && adb exec-out cat /sdcard/w.xml > w.xml
python tools/market_check.py check --android w.xml --density 320 --claims claims.json --seen seen.json
python tools/market_check.py check --url https://example.com --claims claims.json
python tools/market_check.py probe     # paste in devtools: measures the live page, then check --screen
```

`seen.json` holds the two answers only a person or a vision model can give, each with what was seen:
`{"transformation": [true, "selfie inset beside the costume"], "range": [false, "one costume only"]}`. There is no score without it.

| Order | What the screen must do | Usual fix |
| --- | --- | --- |
| 1 | Show the change | Before and after together, moving if possible |
| 2 | Promise one thing in 10 words or fewer | Outcome, not feature: "One selfie. Any character." |
| 3 | Show the range | Three or more real results people can tap |
| 4 | Let people touch something before an account | Example picker, sample result, live demo |
| 5 | State the offer in units people understand | "4 free previews a month", not "free credits" |
| 6 | Button names the gain | "Try it free", with the sign-in method in small text below |
| 7 | Answer the first worry beside the button | "No card needed", if true |

Proof ranks: result shown on screen, then named customer with a specific outcome, then review count with a link, then logos. A new product has only the first, so make it big; do not invent the rest.

## Copy

Headline angles: **before to after** ("From selfie to Gojo"), **outcome** (what they walk away with), **problem removed** ("Know it fits before you sew it"), **range** ("One selfie. Any character."). Read each one alone: if a competitor could use it unchanged, it is too vague. Turn features into results by asking "so what?" until the answer is about the reader. Match the product's existing voice on four scales: formal to casual, serious to playful, technical to simple, reserved to bold. Quote the lines that show it.

## Words and numbers

```
python tools/market_copy.py draft.md --claims claims.json                    # claims, pressure, filler
python tools/market_copy.py listing.json --as play-store --claims claims.json # also google-ad, app-store, x
python tools/market_numbers.py abtest --rate 2 --lift 25 --daily 300         # is a test even possible
python tools/market_numbers.py abresult --a 40/2000 --b 62/2000              # did it settle anything
python tools/market_numbers.py unit --price 9.99 --cost 2 --churn 8 --free-cost 0.16 --convert 3
```

Never do this arithmetic in your head, and never fill a missing input with an industry average: leave it out and say what is missing. Run `abtest` before promising a test; a small product often can not reach the number, and then the honest move is one bold change judged by talking to people. "Not settled" and "could be chance" mean exactly that.

## Other jobs

Same three rules and method. Details that change per job are in [playbooks.md](playbooks.md): full audit, funnel, launch, email, ads, social, competitors, brand voice, SEO copy, proposal, customer interviews, one channel, AI answers, keeping customers, campaign plan, red team.

## Limits

The checker reads text and layout; it can not tell whether a picture is good. Passing every check means nothing obvious is wrong, not that people will buy. Only a real test shows that.
