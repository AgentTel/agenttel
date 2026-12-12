/**
 * How a dialog and the overlay behind it come and go: in with a fade (the dialog grows a little too), out with a fade.
 *
 * Radix keeps an element that is closing on the page until its closing animation ends: Presence waits for its
 * animationend, unless the element's animation-name is none. Under reduced motion index.css cuts every animation to
 * 0.01 ms, and WebKit fired that animation's events late: a dialog closed with Escape stayed on screen, with focus
 * inside it. So under reduced motion these have no closing animation, and Presence takes them out at once. Only
 * these: anything else waiting on animationend still gets its 0.01 ms one.
 *
 * Anything Radix mounts that fades out on close uses these, or carries the same motion-reduce class. So does a tooltip,
 * menu or popover content with any animation, even one it runs open too, as the tooltip's fade-in: Radix's Popper holds
 * that animation off until it has placed the content, so Presence learns it only from its animationstart, and a close
 * before that event waits for the animationend. WebKit kept a tooltip on screen that way after Tab moved on.
 * src/lib/__tests__/closing-animations.test.tsx checks for it in each string in src's .ts and .tsx files, tests aside,
 * whose classes start an animation on close: a data-[state=closed]:animate-… class, by name or by [value], or a plain animate-… one
 * that an open state's animate-… class overrides. It reads one string at a time, and no .css file. It checks each
 * Popper content's opening tag in those files too, for any animation it runs once closed.
 */
export const OVERLAY_MOTION = 'data-[state=open]:animate-fade-in data-[state=closed]:animate-fade-out motion-reduce:data-[state=closed]:animate-none'
export const DIALOG_MOTION = 'data-[state=open]:animate-scale-in data-[state=closed]:animate-fade-out motion-reduce:data-[state=closed]:animate-none'
