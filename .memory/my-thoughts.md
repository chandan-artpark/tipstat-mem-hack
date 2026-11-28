the example on karya, I suppose if the memory is somewhat vague or nothing contains about karya in the graphs it should always go for a full text search for the ground truths. Also this can be dynamic and not limited to one node, it can see whereever kavya was mentioned. we shouldn't hinder the searching to be only one node or one search item. Fully agentic and flexible, because the message history is the ground truth and if there's nothing in this then it should say it found nothing or the do the appropriate thing.

Possible in some cases that for /answer and /act that memory extraction from the LLM can get certain things wrong, the search it does based on this should always go to the ground truth.

I suppose we can also have a keyword match if karya then we can have the 1st call in answer and act have these pre-filled before the search as a head start. See which elements makes sense here.

1. You exist twice: there's a node for you and a separate teammate "Arjun".

I think all 3 should know who the user is since this is personalization and add another if there's something really different in the ground truth

2. Duplicates: two gym routine nodes, and some carried items repeat real ones.
maybe strengthen prompts to not duplicate here ? only add it needed or add a very_related_to node_id

3. Noise: parking, build failures and credential rotation are stored.
add a noise tag if this makes sense

4. Over-cautious: it says episode 6 is next but "can't confirm it".
prompt adjustments but make it generalistic

5. Rohan update: used 46k of 60k tokens, shared work news with a friend and added "Work's been busy".
idk you do what's needed which can survive other test cases

6. Deletions have no limit: it removed a carried item on an ordinary message. That one was minor, but nothing stops a larger wrong deletion.
very important to restrist what's deleted maybe it should respond with a node or rather use the update to update it as NULL or something, a targeted update

## New ones

- few shots can have better examples to search more dynamically, we dont really want to limit it to one node, message or datetime. Also if this tool result is too long and gets out of context incase the model searches for a lot of things we should restrict it or tune this appropriately so we can prune while still getting information

- Cleaner prompts for act and answer, in a way where it doesn't cause failures but more crisp and cleaner and verbose explanations where needed