import { configDefaults, defineConfig, mergeConfig } from 'vitest/config'
import vite from './vite.config'

const timingSuite = 'src/__tests__/perf50whPollingHeavyViews.test.tsx'

// Run wall-clock assertions without competing jsdom workers. Keep the rest
// parallel, with the same setup and timeouts in both groups.
export default mergeConfig(vite, defineConfig({
  test: {
    projects: [
      {
        extends: true,
        test: { name: 'ui', exclude: [...configDefaults.exclude, timingSuite] },
      },
      {
        extends: true,
        test: { name: 'timing', include: [timingSuite], sequence: { groupOrder: 1 } },
      },
    ],
  },
}))
