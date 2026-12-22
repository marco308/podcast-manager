import { AxiosError, AxiosHeaders, type InternalAxiosRequestConfig } from 'axios';
import { beforeEach, describe, expect, it } from 'vitest';
import apiClient, { clearCsrfToken, getErrorMessage } from './client';

type Reply = { status: number; data?: unknown };

function failure(config: InternalAxiosRequestConfig, { status, data }: Reply): AxiosError {
  return new AxiosError(`Request failed with status code ${status}`, undefined, config, null, {
    status,
    data,
    statusText: '',
    headers: {},
    config,
  });
}

// Answers requests from `reply`, recording the CSRF token each one carried.
function serve(reply: (config: InternalAxiosRequestConfig, call: number) => Reply) {
  const sent: { url?: string; token: unknown }[] = [];
  apiClient.defaults.adapter = async (config) => {
    sent.push({ url: config.url, token: config.headers['X-CSRF-Token'] });
    const answer = reply(config, sent.length);
    if (answer.status >= 400) throw failure(config, answer);
    return { ...answer, data: answer.data, statusText: '', headers: {}, config };
  };
  return sent;
}

const CSRF_REFUSED = { status: 403, data: { detail: 'CSRF token invalid' } };

describe('CSRF retry', () => {
  beforeEach(() => {
    clearCsrfToken();
    document.cookie = 'csrf_token=old';
  });

  it('retries once with the token now in the cookie', async () => {
    const sent = serve((_, call) => {
      if (call > 1) return { status: 200, data: 'ok' };
      document.cookie = 'csrf_token=new';
      return CSRF_REFUSED;
    });

    const response = await apiClient.post('/things');

    expect(response.data).toBe('ok');
    expect(sent.map((r) => r.token)).toEqual(['old', 'new']);
  });

  it('asks the server for the token when the cookie is gone', async () => {
    const sent = serve((config, call) => {
      if (config.url === '/auth/csrf-token') return { status: 200, data: { csrf_token: 'given' } };
      if (call > 1) return { status: 200 };
      document.cookie = 'csrf_token=; expires=Thu, 01 Jan 1970 00:00:00 GMT';
      return CSRF_REFUSED;
    });

    await apiClient.post('/things');

    expect(sent.at(-1)).toEqual({ url: '/things', token: 'given' });
  });

  it('gives up after one retry', async () => {
    const sent = serve(() => CSRF_REFUSED);

    await expect(apiClient.post('/things')).rejects.toThrow();
    expect(sent).toHaveLength(2);
  });

  it('does not retry any other 403', async () => {
    const sent = serve(() => ({ status: 403, data: { detail: 'Not yours' } }));

    await expect(apiClient.post('/things')).rejects.toThrow();
    expect(sent).toHaveLength(1);
  });
});

describe('getErrorMessage', () => {
  const config = { headers: new AxiosHeaders() };

  it.each([
    ['a detail string', { status: 409, data: { detail: 'Already linked' } }, 'Already linked'],
    ['validation errors', { status: 422, data: { detail: [{ msg: 'Too long' }] } }, 'Too long'],
    ['a proxy error page', { status: 502, data: '<html>' }, /unreachable/],
  ])('reads %s', (_, reply, expected) => {
    expect(getErrorMessage(failure(config, reply))).toMatch(expected);
  });
});
