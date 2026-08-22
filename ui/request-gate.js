export function createRequestGenerationGate() {
  let generation = 0;

  return Object.freeze({
    begin() {
      generation += 1;
      return generation;
    },
    invalidate() {
      generation += 1;
    },
    isLatest(candidate) {
      return candidate === generation;
    },
  });
}
