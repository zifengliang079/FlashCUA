"""Is a reply one FlashCUA command? A reply is valid when it holds exactly one valid command (ril's reader and checker); prose around it does not count. And what to do when it is not:
ask again in the same turn, twice at most (1: the newest screenshot and a short reminder of the form; 2: no thinking, the reply starts with «), then stop the step for a person."""
import ril

REMINDER = ("Your last answer was not exactly one command, so nothing was carried out. Answer with one command between « and », for example «click!200,300». "
            "If the task is finished, answer «done!\"what you did or found\"».")
HUMAN = '«fail!"human: invalid format"»'            # (the Mac's words for a step that needs a person: fail!"human: ...")
RETRIES = 2


def check(reply):
    """-> None if valid, else why in a few words. `reply`: the model's text, or the program found in it; prose around the command is ignored."""
    reply = reply or ""; steps = ril.Reader().feed(reply)                                  # (typed text is a step of its own, and the reader gives no event for the type! that holds it)
    if not steps: return "no command" if "«" not in reply or not reply.strip() else "empty command"
    return "more than one command" if len(steps) > 1 else ril.problem(steps[0])         # (type!"a">type!"b" is two text steps)


def action(attempt, why):
    """What next, after reply number `attempt` (1, 2, 3) was judged: accept | remind (ask again with the reminder) | force (ask again, no thinking, starting with «) | human"""
    return "accept" if why is None else ("remind", "force", "human")[min(attempt, RETRIES + 1) - 1]
