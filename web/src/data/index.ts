import raw from './benchmarks.json';
import type { Benchmarks } from './types';

export const data = raw as unknown as Benchmarks;
export const REPO_URL = data.repoUrl;
export type * from './types';
