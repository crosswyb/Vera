import {defineConfig,mergeConfig} from 'vitest/config'
import standard from '../vite.config'
export default mergeConfig(standard,defineConfig({test:{include:['acceptance/*.live.tsx'],testTimeout:20000}}))
