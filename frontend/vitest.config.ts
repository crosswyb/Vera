import { configDefaults, defineConfig, mergeConfig } from 'vitest/config'
import vite from './vite.config'

const timingSuite = 'src/__tests__/perf50whPollingHeavyViews.test.tsx'
const diffTimingSuite = 'src/__tests__/perf50whR3DiffChat.test.tsx'

// Run wall-clock assertions without competing jsdom workers. Keep the rest
// parallel, with the same setup and timeouts in all groups.
export default mergeConfig(vite, defineConfig({
  test: {
    projects: [
      {
        extends: true,
        test: { name: 'ui', exclude: [...configDefaults.exclude, timingSuite, diffTimingSuite] },
      },
      {
        extends: true,
        test: { name: 'timing', include: [timingSuite], sequence: { groupOrder: 1 } },
      },
      {
        extends: true,
        test: { name: 'diff-timing', include: [diffTimingSuite], sequence: { groupOrder: 2 } },
      },
    ],
  },
}))
