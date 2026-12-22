import { describe, expect, it } from 'vitest';
import { membershipToSave, type MembershipRow } from './membership';

const row = (id: number, overrides: Partial<MembershipRow> = {}): MembershipRow => ({
  id,
  episode_limit: null,
  pick_from: null,
  ...overrides,
});

describe('membershipToSave', () => {
  it('sends nothing when nothing changed', () => {
    expect(membershipToSave([row(1), row(2)], [row(1), row(2)], 'standard')).toBeNull();
  });

  it.each([
    ['an added podcast', [row(1), row(2), row(3)], [1, 2, 3]],
    ['a removed podcast', [row(2)], [2]],
    ['every podcast removed', [], []],
    ['a new order', [row(2), row(1)], [2, 1]],
  ])('sends the full list for %s', (_, draft, expected) => {
    const body = membershipToSave([row(1), row(2)], draft, 'standard');

    expect(body?.items.map((i) => i.podcast_id)).toEqual(expected);
    // What was on screen, so the server can keep a podcast it added since.
    expect(body?.shown_podcast_ids).toEqual([1, 2]);
  });

  it('sends set and cleared overrides', () => {
    const body = membershipToSave(
      [row(1), row(2, { episode_limit: 3 })],
      [row(1, { pick_from: 'oldest' }), row(2)],
      'standard'
    );

    expect(body?.items).toEqual([
      { podcast_id: 1, episode_limit: null, pick_from: 'oldest' },
      { podcast_id: 2, episode_limit: null, pick_from: null },
    ]);
  });

  it('drops a random pick only when the playlist is not a sleep one', () => {
    const rows = [row(1, { pick_from: 'random' })];

    expect(membershipToSave(rows, rows, 'sleep')).toBeNull();
    expect(membershipToSave(rows, rows, 'standard')?.items[0].pick_from).toBeNull();
  });
});
