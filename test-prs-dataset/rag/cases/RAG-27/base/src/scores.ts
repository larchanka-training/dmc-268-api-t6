/** Mean score of a round; 0 when nobody has answered yet. */
export function averageScore(scores: number[]): number {
  const total = scores.reduce((sum, score) => sum + score, 0);
  return scores.length === 0 ? 0 : total / scores.length;
}
