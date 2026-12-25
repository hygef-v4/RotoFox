/**
 * Click and box prompts with undo/redo, kept separately for every
 * (frame, object) pair so that an edit can never land on another frame or layer.
 *
 * `history` is a plain Map owned by the caller.
 */

const EMPTY = { points: [], box: null };

const keyOf = (frame, objId) => `${frame}:${objId}`;

export function promptsAt(history, frame, objId) {
  return history.get(keyOf(frame, objId))?.now ?? EMPTY;
}

/** Record a new action. `change` replaces `points` or `box` (one box per frame). */
export function pushPrompts(history, frame, objId, change) {
  const entry = history.get(keyOf(frame, objId)) ?? { past: [], now: EMPTY, future: [] };
  history.set(keyOf(frame, objId), {
    past: [...entry.past, entry.now],
    now: { ...entry.now, ...change },
    future: [],
  });
}

/** Undo (-1) or redo (+1). Returns false when there is nothing to step to. */
export function stepPrompts(history, frame, objId, direction) {
  const entry = history.get(keyOf(frame, objId));
  const [from, to] = direction < 0 ? ['past', 'future'] : ['future', 'past'];
  if (!entry || entry[from].length === 0) return false;
  history.set(keyOf(frame, objId), {
    [from]: entry[from].slice(0, -1),
    [to]: [...entry[to], entry.now],
    now: entry[from][entry[from].length - 1],
  });
  return true;
}

export function dropObject(history, objId) {
  Array.from(history.keys())
    .filter((key) => key.endsWith(`:${objId}`))
    .forEach((key) => history.delete(key));
}
