import { renderToStaticMarkup } from 'react-dom/server';
import { MemoryRouter } from 'react-router-dom';
import { describe, expect, it, vi } from 'vitest';
import type { IManualSubmitPayload, IManualSubmitResp } from '@/api/tasks';
import { ManualSubmitForm } from '@/components/ManualSubmitDialog';
import {
  buildManualSubmitPayload,
  closeManualSubmit,
  MANUAL_SUBMIT_COMMAND,
  MANUAL_TEXT_LIMIT,
  openManualSubmit,
  runManualSubmit,
  subscribeManualSubmit,
  validateManualSubmitText,
  type ManualSubmitOptions,
} from '@/lib/manualSubmit';
import DashboardPage from '@/pages/DashboardPage/DashboardPage';
import InboxPage from '@/pages/InboxPage/InboxPage';
import TasksPage from '@/pages/TasksPage/TasksPage';

const noop = () => undefined;

describe('manualSubmit 表单校验、提交与防抖', () => {
  it('校验空值与长度上限', () => {
    expect(validateManualSubmitText('')).toContain('请输入');
    expect(validateManualSubmitText('   \n  ')).toContain('请输入');
    expect(validateManualSubmitText('x'.repeat(MANUAL_TEXT_LIMIT + 1))).toContain(String(MANUAL_TEXT_LIMIT));
    expect(validateManualSubmitText('https://115cdn.com/s/sw123?password=abcd')).toBeNull();
  });

  it('按目录与自动转存开关构建提交参数', () => {
    expect(buildManualSubmitPayload({
      text: '  https://115cdn.com/s/sw123?password=abcd  ',
      saveDirAlias: '',
      autoApprove: false,
    })).toEqual({
      text: 'https://115cdn.com/s/sw123?password=abcd',
      save_dir_alias: null,
      auto_approve: false,
    });

    expect(buildManualSubmitPayload({
      text: '繁花 https://115cdn.com/s/sw123',
      saveDirAlias: '剧集',
      autoApprove: true,
    })).toEqual({
      text: '繁花 https://115cdn.com/s/sw123',
      save_dir_alias: '剧集',
      auto_approve: true,
    });
  });

  it('空值拦截不发请求并显示校验提示', async () => {
    const submit = vi.fn();
    const setError = vi.fn();
    const toastSuccess = vi.fn();
    const toastError = vi.fn();
    const onSuccess = vi.fn();
    let busy = false;

    const resp = await runManualSubmit(
      { text: '   ', saveDirAlias: '', autoApprove: false },
      {
        isSubmitting: () => busy,
        setSubmitting: (v) => { busy = v; },
        setError,
        submit,
        toastSuccess,
        toastError,
        onSuccess,
      },
    );

    expect(resp).toBeNull();
    expect(submit).not.toHaveBeenCalled();
    expect(setError).toHaveBeenCalledWith(expect.stringContaining('请输入'));
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(onSuccess).not.toHaveBeenCalled();
  });

  it('提交中防抖拒绝重复请求，成功后提示带任务 ID 的 Toast 并回调刷新', async () => {
    let resolveSubmit!: (resp: IManualSubmitResp) => void;
    const submit = vi.fn((_payload: IManualSubmitPayload) => new Promise<IManualSubmitResp>((resolve) => {
      resolveSubmit = resolve;
    }));
    const setError = vi.fn();
    const toastSuccess = vi.fn();
    const toastError = vi.fn();
    const onSuccess = vi.fn();
    let busy = false;

    const deps = {
      isSubmitting: () => busy,
      setSubmitting: (v: boolean) => { busy = v; },
      setError,
      submit,
      toastSuccess,
      toastError,
      onSuccess,
    };
    const form = {
      text: 'https://115cdn.com/s/sw123?password=abcd',
      saveDirAlias: '电影',
      autoApprove: true,
    };

    const first = runManualSubmit(form, deps);
    // 提交期间第二次点击直接被防抖吞掉
    const second = await runManualSubmit(form, deps);
    expect(second).toBeNull();
    expect(submit).toHaveBeenCalledTimes(1);
    expect(submit).toHaveBeenCalledWith({
      text: 'https://115cdn.com/s/sw123?password=abcd',
      save_dir_alias: '电影',
      auto_approve: true,
    });

    resolveSubmit?.({ ok: true, task_id: 'manual-99', state: 'received' });
    const result = await first;
    expect(result).toEqual({ ok: true, task_id: 'manual-99', state: 'received' });
    expect(busy).toBe(false);
    expect(toastSuccess).toHaveBeenCalledWith(expect.stringContaining('manual-99'));
    expect(toastError).not.toHaveBeenCalled();
    expect(onSuccess).toHaveBeenCalledWith({ ok: true, task_id: 'manual-99', state: 'received' });
  });

  it('后端报错时展示中文错误并弹出错误 Toast，不关闭弹窗', async () => {
    const submit = vi.fn().mockRejectedValue(new Error('未检测到有效的 115 分享链接或 ed2k 链接'));
    const setError = vi.fn();
    const toastSuccess = vi.fn();
    const toastError = vi.fn();
    const onSuccess = vi.fn();
    let busy = false;

    const resp = await runManualSubmit(
      { text: '普通文本', saveDirAlias: '', autoApprove: false },
      {
        isSubmitting: () => busy,
        setSubmitting: (v) => { busy = v; },
        setError,
        submit,
        toastSuccess,
        toastError,
        onSuccess,
      },
    );

    expect(resp).toBeNull();
    expect(busy).toBe(false);
    expect(setError).toHaveBeenLastCalledWith('未检测到有效的 115 分享链接或 ed2k 链接');
    expect(toastError).toHaveBeenCalledWith('未检测到有效的 115 分享链接或 ed2k 链接');
    expect(toastSuccess).not.toHaveBeenCalled();
    expect(onSuccess).not.toHaveBeenCalled();
  });

  it('全局事件总线正确发布与关闭弹窗请求', () => {
    const received: Array<ManualSubmitOptions | null> = [];
    const unsub = subscribeManualSubmit((req) => received.push(req));
    openManualSubmit({ dirs: ['电影', '剧集'] });
    closeManualSubmit();
    unsub();

    expect(received[0]).toBeNull();
    expect(received[1]?.dirs).toEqual(['电影', '剧集']);
    expect(received[2]).toBeNull();
  });
});

describe('ManualSubmitForm 渲染与页面入口', () => {
  it('渲染多行输入、保存目录选项与自动转存开关', () => {
    const html = renderToStaticMarkup(
      <ManualSubmitForm
        text=""
        saveDirAlias=""
        autoApprove={false}
        dirs={['默认', '电影', '动漫']}
        submitting={false}
        error=""
        onTextChange={noop}
        onSaveDirChange={noop}
        onAutoApproveChange={noop}
        onCancel={noop}
        onSubmit={noop}
      />,
    );
    expect(html).toContain('粘贴 115 分享链接、ed2k 链接或完整资源消息');
    expect(html).toContain('自动匹配目录');
    expect(html).toContain('电影');
    expect(html).toContain('动漫');
    expect(html).toContain('识别后直接转存');
    expect(html).toContain('命中重片、洗版确认、索引不可用或低置信度时仍停在待审批');
    expect(html).toContain('投递资源');
  });

  it('提交中禁用按钮并显示加载态，报错时展示 alert', () => {
    const html = renderToStaticMarkup(
      <ManualSubmitForm
        text="https://115cdn.com/s/sw123"
        saveDirAlias="电影"
        autoApprove
        dirs={['电影']}
        submitting
        error="未检测到有效的 115 分享链接或 ed2k 链接"
        onTextChange={noop}
        onSaveDirChange={noop}
        onAutoApproveChange={noop}
        onCancel={noop}
        onSubmit={noop}
      />,
    );
    expect(html).toContain('提交中…');
    expect(html).toMatch(/<button[^>]*type="submit"[^>]*disabled=""/);
    expect(html).toContain('role="alert"');
    expect(html).toContain('未检测到有效的 115 分享链接或 ed2k 链接');
  });

  it('检片台、批量待审批页、任务页与命令菜单均提供手动投递入口', () => {
    const inboxHtml = renderToStaticMarkup(
      <MemoryRouter initialEntries={['/inbox']}>
        <InboxPage />
      </MemoryRouter>,
    );
    expect(inboxHtml).toContain('手动投递');

    const tasksHtml = renderToStaticMarkup(
      <MemoryRouter initialEntries={['/tasks']}>
        <TasksPage />
      </MemoryRouter>,
    );
    expect(tasksHtml).toContain('手动投递');

    const dashHtml = renderToStaticMarkup(
      <MemoryRouter initialEntries={['/dashboard']}>
        <DashboardPage />
      </MemoryRouter>,
    );
    expect(dashHtml).toContain('手动投递');

    expect(MANUAL_SUBMIT_COMMAND.label).toBe('手动投递链接 / 资源');
    expect(MANUAL_SUBMIT_COMMAND.keywords).toContain('ed2k');
    expect(MANUAL_SUBMIT_COMMAND.keywords).toContain('115');
  });
});
