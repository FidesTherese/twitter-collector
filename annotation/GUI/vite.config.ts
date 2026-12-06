import vue from '@vitejs/plugin-vue';
import { viteSingleFile } from 'vite-plugin-singlefile';
import { defineConfig } from 'vitest/config';

export default defineConfig({
  base: './',
  plugins: [vue(), viteSingleFile()],
  build: { target: 'chrome122', modulePreload: { polyfill: false } },
  test: { environment: 'jsdom', maxWorkers: 1 },
});
