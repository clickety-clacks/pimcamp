// Continue the connected Chromium journey on the mail link issued by the CLI.
export async function exerciseMail(call, evaluate, url) {
  await call('Page.navigate', { url });
  const deadline = Date.now() + 15000;
  while (true) {
    if (await evaluate('document.querySelector("#source-subject")?.textContent === "Re: Quarterly review" && !document.querySelector("#open-reply").disabled')) break;
    if (Date.now() > deadline) throw Error('The CLI link did not open the fixture message');
    await new Promise(resolve => setTimeout(resolve, 50));
  }
  await evaluate(`(async () => {
    const el = id => document.getElementById(id);
    const waitFor = async (predicate, description) => {
      const deadline = Date.now() + 10000;
      while (!predicate()) {
        if (Date.now() > deadline) throw Error(description);
        await new Promise(resolve => setTimeout(resolve, 25));
      }
    };
    el('open-reply').click();
    await waitFor(() => !el('editor').hidden && el('reply-to').value.includes('reply-one@example.test'),
                  'Reply did not load its source recipients');
    el('reply-from').value = 'owner@example.test';
    el('reply-from').dispatchEvent(new Event('change', {bubbles: true}));
    el('reply-body').value = 'Reviewed browser reply';
    el('reply-body').dispatchEvent(new Event('input', {bubbles: true}));
    await waitFor(() => el('review-body').textContent.includes('Reviewed browser reply') && !el('send-reply').disabled,
                  'Reviewed reply did not become sendable');
    el('send-reply').click();
    await waitFor(() => el('composer-card').dataset.state === 'sent', 'Reply did not reach sent state');
  })()`);
  console.log('Passed connected mail reader, reply review and explicit fixture submission.');
}
