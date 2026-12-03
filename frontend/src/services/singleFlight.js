// Single-flight: while one async task is in flight, every caller shares the SAME promise.
// When it settles (fulfilled or rejected), the next caller starts a fresh task.
// Used so N concurrent 401s trigger exactly ONE token refresh (no refresh storms).
export function createSingleFlight() {
  let pending = null;

  return {
    get pending() {
      return pending !== null;
    },
    // task is a () => Promise. Concurrent calls while pending return the same promise.
    run(task) {
      if (pending) return pending;
      pending = Promise.resolve()
        .then(task)
        .finally(() => {
          pending = null;
        });
      return pending;
    },
  };
}
