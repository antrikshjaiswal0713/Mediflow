export function createSingleFlightGuard() {
  let activeController = null;
  let activeId = 0;

  return {
    isActive() {
      return activeController !== null;
    },
    start() {
      if (activeController !== null) {
        return null;
      }
      const controller = new AbortController();
      const requestId = ++activeId;
      activeController = controller;

      return {
        signal: controller.signal,
        isCurrent: () => activeController === controller && activeId === requestId,
        finish: () => {
          if (activeController === controller) {
            activeController = null;
          }
        },
      };
    },
    cancel() {
      if (activeController !== null) {
        const controller = activeController;
        activeController = null;
        controller.abort();
      }
    },
  };
}
