/* Track request acceptance and execution separately. Credentials never enter storage. */
function createWorkflowDispatcher({workflowUrl, fetcher = globalThis.fetch,
  sleep = ms => new Promise(resolve => setTimeout(resolve, ms)), now = () => Date.now(),
  onAccepted = () => {}, onStatus = () => {}, intervalMs = 15000, maxAttempts = 60}) {
  const repoApi = workflowUrl.split('/actions/workflows/')[0];
  const runLink = id => repoApi.replace('api.github.com/repos/', 'github.com/') + '/actions/runs/' + id;
  async function request(url, token, options = {}) {
    let response;
    try {
      response = await fetcher(url, {...options, credentials: 'omit', redirect: 'error',
        headers: {Accept: 'application/vnd.github+json', Authorization: 'Bearer ' + token,
          'Content-Type': 'application/json', 'X-GitHub-Api-Version': '2022-11-28'}});
    } catch (_) {
      throw new Error('GitHub 응답을 확인하지 못했습니다. 다시 요청하기 전에 Actions 실행 목록을 확인하세요.');
    }
    if (!response.ok) {
      throw new Error({
        401: '토큰이 만료되었거나 유효하지 않습니다.',
        403: '토큰의 Actions 읽기 및 쓰기 권한 또는 조직 승인을 확인하세요.',
        404: '저장소 또는 워크플로에 대한 토큰 접근 권한을 확인하세요.',
        422: 'GitHub에서 워크플로가 활성 상태인지 확인하세요.',
        429: 'GitHub 요청 한도에 도달했습니다. 잠시 후 다시 시도하세요.',
      }[response.status] || `GitHub 요청을 처리하지 못했습니다 (${response.status}).`);
    }
    return response;
  }
  async function read(url, token) {
    const response = await request(url, token);
    try { return await response.json(); }
    catch (_) { throw new Error('GitHub 실행 상태 응답을 읽지 못했습니다. Actions에서 확인하세요.'); }
  }
  const listUrl = workflowUrl + '/runs?event=workflow_dispatch&branch=main&per_page=10';
  return {
    async dispatch(token) {
      // Exclude earlier queued/running requests so an old run cannot be reported as this one.
      const previous = await read(listUrl, token);
      const known = new Set((previous.workflow_runs || []).map(run => String(run.id)));
      const requestedAt = now();
      await request(workflowUrl + '/dispatches', token, {method: 'POST', body: JSON.stringify({ref: 'main'})});
      onAccepted();
      onStatus({phase: 'queued', message: '실행 요청이 접수됐습니다. GitHub Actions 작업을 확인하고 있습니다.'});
      let runId;
      for (let attempt = 0; attempt < maxAttempts; attempt++) {
        if (!runId) {
          const listed = await read(listUrl, token);
          const candidates = (listed.workflow_runs || []).filter(run =>
            !known.has(String(run.id)) && /^\d+$/.test(String(run.id)) &&
            run.event === 'workflow_dispatch' && run.head_branch === 'main' &&
            Date.parse(run.created_at) >= requestedAt - 2000);
          candidates.sort((a, b) => Number(a.id) - Number(b.id));
          runId = candidates[0]?.id;
        }
        if (runId) {
          const run = await read(repoApi + '/actions/runs/' + runId, token);
          const url = runLink(runId);
          if (run.status === 'completed') {
            if (run.conclusion === 'success') {
              onStatus({phase: 'success', runUrl: url, message: '데이터 동기화 실행이 성공했습니다. Pages 배포 반영을 확인하고 있습니다.'});
              return {state: 'success', runUrl: url};
            }
            let failedStep = '';
            try {
              const jobs = await read(repoApi + '/actions/runs/' + runId + '/jobs', token);
              failedStep = (jobs.jobs || []).flatMap(job => job.steps || []).find(step => step.conclusion === 'failure')?.name || '';
            } catch (_) { /* The terminal run result is sufficient when job details are inaccessible. */ }
            const conclusion = {cancelled: '취소', timed_out: '시간 초과', action_required: '추가 조치 필요'}[run.conclusion] || '실패';
            onStatus({phase: 'error', runUrl: url, message: `동기화 실행 ${conclusion}${failedStep ? ' · 단계: ' + failedStep : ''}. 기존 성공 화면을 유지합니다.`});
            return {state: 'failure', runUrl: url};
          }
          onStatus({phase: 'running', runUrl: url,
            message: run.status === 'in_progress' ? '데이터를 수집하고 있습니다. 완료 후 배포된 화면을 확인합니다.' : 'GitHub Actions 실행 대기 중입니다.'});
        }
        if (attempt + 1 < maxAttempts) await sleep(intervalMs);
      }
      const url = runId ? runLink(runId) : workflowUrl.replace('api.github.com/repos/', 'github.com/');
      onStatus({phase: 'error', runUrl: url, message: '실행 상태 확인 시간이 초과됐습니다. Actions에서 결과를 확인하세요.'});
      return {state: 'timeout', runUrl: url};
    },
  };
}
if (typeof module !== 'undefined' && module.exports) module.exports = {createWorkflowDispatcher};
