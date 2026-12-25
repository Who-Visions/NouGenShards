# Playbooks

Read only the one you need. The three rules and the method in `SKILL.md` apply to all of them.

## Full audit
Look at the home page plus up to five others: pricing, product, about, sign-up, blog. Cover six areas: message, path to buying, being found, difference from alternatives, trust, growth. Give each a list of pass, fail and unknown with evidence. Rank fixes by effect against effort: **now** (under a day), **next** (under a month), **later**. Lead with the three that matter most. For a big site, split the areas across free fleet lanes and review what comes back.

## Funnel
List each step from first sight to paid and the one action on it. At every step ask: is the purpose clear, does it follow from the last step, is there a reason to go on, what gets in the way, what is missing that would build trust. Usual leaks: account required before seeing value, more than three fields, price shown without context, more than three plans, costs that appear late, no way back from an error. Use recorded counts per step. If there are none, say so and list the events to add. Revenue per visitor = revenue / visitors is the number to move.

## Launch
Need first: what, who, goal, date, channels with real sizes, price, existing users, budget. Shape: **foundation** (positioning sentence, page, tracking), **audience** (useful posts, early testers, real quotes with permission), **tease**, **launch day** (one owner per task, replies staffed), **after** (thank people, fix what broke, compare with the goal). Shrink the timeline to fit; do not drop tracking or testers. Nothing is sent or posted without the operator's word.

## Email
One email, one job, one link. Give before asking: about three useful emails per ask. Sequences: welcome (5-7), onboarding (5-7, tied to what the person has done), nurture (6-8), launch (8-12), win-back (3-4), abandoned checkout (3-4), cold (3-5). Subject under 50 characters with the important words first; write the preview text too. Include a working unsubscribe and postal address, and only mail people who agreed or whom the law allows.

## Ads
One audience, one promise, one page. The page headline repeats the ad's promise. Write angles, not variations: problem, outcome, proof, comparison, objection answered. Check the platform's current character limits and policies before writing. People who have never heard of you get a lesson or a result; people who visited get proof and answers; people who nearly bought get the offer. Change one thing per test. Spending money is always the operator's call.

## Social
Pick two or three places where the audience already is. Four or five themes: teach, behind the scenes, results, conversation, offer, with offers around one post in ten. The first line or first three seconds carries the post, so open with the result or the surprise. One strong piece becomes many: long post, thread, carousel, clip, email. Draft only; the operator posts.

## Competitors
Three kinds: same product, different product for the same problem, and doing nothing. For each, record headline, price, main promise, what reviewers praise, what they complain about and why they leave, with a link and the date read. Look for the complaint nobody answers. Build a comparison page only from facts you can link, and include where the other one is better.

## Brand voice
Collect 10 or more real samples. Place them on the four scales in `SKILL.md` with quotes. Write: words we use, words we avoid, three do and do-not pairs, and how the tone shifts for errors, sales and support. Test by rewriting one existing paragraph.

## SEO copy
One page, one search intent. Title around 50-60 characters with the subject first; description around 150 that earns the click; one H1; headings in order; images with honest alt text; links whose words say where they go. Answer the question in the first paragraph. Write for the reader; do not repeat keywords to hit a count.

## Proposal
Ask before writing: how do they make money, who is the best customer, what have they tried, what does success look like in numbers, who decides and when. Then: their situation in their words, what you found with evidence, what you will do, timeline, price with two or three options, what you need from them, next step. Promise work and reporting, never results you do not control.

## Customer interviews
Ask about what people did, never what they think of the idea. Drop any question that praise or a prediction can answer: "would you use this?" goes, "what did you do last time?" stays. Best people first: those who switched recently, those struggling now, those who left, then current users, then strangers who fit. Friends are practice, not evidence. Ask for 15-20 minutes about the problem and do not sell. Five to start with: when did this last happen, what did you do, what did that cost you, what else have you tried, what made you stop. Write down exact words. Count how many people said each thing, keep roles instead of names, and list what contradicts the plan first. Their words become headlines.

## One channel
Many channels fed a little teach nothing. List every plausible one with a one-line reason, keep three to five, and score each 0-3 with evidence on four things: buyers are already there, we have the hours and like doing it, it suits how this is bought and priced, it gives a signal within four weeks. A 0 on the first two removes it. Pick one, name the runner-up, and set the review date and the number that ends it before starting. If a channel already brings people, feed that one first.

## AI answers
Do assistants name us when a buyer asks? Write 10 or more real buyer questions, most of them without our name, and freeze the list. Ask each engine in a fresh signed-out chat, log every answer in a CSV (`engine,prompt_id,brands_mentioned,sources_cited`, lists separated by `;`), and track the same rivals each time. Run `market_numbers.py answers --log now.csv --brand NAME --domain SITE`; after changes, ask again and add `--before then.csv`. It compares only matching questions and says when a change could be chance. To be easier to quote: answer in the first paragraph, one question per heading, real figures with sources, a visible author and update date, and text that is in the page without scripts. Being named is not a sale.

## Keeping customers
Find the action people who stay take early and people who leave do not, from recorded events, and make it the first thing a new person does. When someone cancels, ask one question, match the offer to the answer (too dear: smaller plan; not using it: pause; missing feature: say honestly if it is coming), and keep cancelling as easy as joining. Failed card: tell them plainly, link to fix it, a few reminders, then stop.

## Campaign plan
One page feeds everything: who, the one promise, three or four supporting points with sources, the action, the goal number, the end date. Then list assets in a CSV (`name,audience,stage,status,link`) and run `market_numbers.py gaps --assets assets.csv --audiences a,b --stages discover,try,pay`. Fill the empty stage nearest to paying before making more of what exists. When the promise changes, check every asset again.

## Red team
Before anything goes out, someone who did not write it tries to break it. Run `market_copy.py`, then read it as the buyer. Each finding quotes the exact line, says what it costs, and gives the fix; no quote, no finding. **Critical**: false, unsourced, or harmful if followed. **Major**: vague enough for a rival to use, or a promise with no proof near it. **Minor**: wording. Do not pad the list; "nothing serious" is a valid result. End with the one fix that matters most.

When a check is repeated, open with what changed since last time: fixed, new, still failing.
