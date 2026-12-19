const state = {
    config: null,
    tasks: { queued: [], processing: [], completed: [], failed: {} },
    status: null,
    currentTab: 'queued',
    logWebSocket: null,
    autoRefresh: null,
    initialized: false,
    recentPage: 1,
    recentSearch: '',
    recentTotal: 0,
    recentPageSize: 20,
    taskPage: 1,
    taskSearch: '',
    taskTotal: 0,
    taskPageSize: 20,
    selectedFiles: [],
    organizeProvider: 'p123',
    organizePollTimer: null,
    organizeIdsByProvider: {},
    recycleBusy: {},
    rssSubTab: 'pool',
    rssCandPage: 1,
    rssCandPageSize: 25,
    rssCandVerdict: '',
    rssCandSearch: '',
    rssStatus: null,
    rssPoolItems: [],
    rssPoolStage: '',
    rssPoolSearch: '',
    subItems: [],
    subFilterState: '',
    subSearch: ''
};

const el = {};

document.addEventListener('DOMContentLoaded', async () => {
    initThemeOnLoginPage();
    bindLoginEvents();
    const authed = await checkAuthApi();
    if (authed) {
        hideLoginPage();
        initApp();
    } else {
        showLoginPage();
    }
});

function bindLoginEvents() {
    const form = document.getElementById('loginForm');
    if (form) form.addEventListener('submit', handleLogin);
    const logoutBtn = document.getElementById('logoutBtn');
    if (logoutBtn) logoutBtn.addEventListener('click', handleLogout);
}

async function initApp() {
    if (state.initialized) return;
    state.initialized = true;
    cacheElements();
    bindEvents();
    await loadInitialData();
    connectDashboardWebSocket();
    startAutoRefresh();
    connectUploadProgressWebSocket();
    initKeyboardShortcuts();
    initMobileMenu();
    initThemeSwitcher();
}

function cacheElements() {
    el.navItems = document.querySelectorAll('.nav-item');
    el.pages = document.querySelectorAll('.page');
    el.statusDot = document.getElementById('statusDot');
    el.statusText = document.getElementById('statusText');
    el.queueCount = document.getElementById('queueCount');
    el.statQueue = document.getElementById('stat-queue');
    el.statProcessing = document.getElementById('stat-processing');
    el.statCompleted = document.getElementById('stat-completed');
    el.statFailed = document.getElementById('stat-failed');
    el.recentActivity = document.getElementById('recent-activity');
    el.taskTabs = document.querySelectorAll('#page-tasks .tab');
    el.taskList = document.getElementById('task-list');
    el.refreshTasksBtn = document.getElementById('refreshTasksBtn');
    el.clearFailedBtn = document.getElementById('clearFailedBtn');
    el.retryAllBtn = document.getElementById('retryAllBtn');
    el.configEditor = document.getElementById('config-editor');
    el.reloadConfigBtn = document.getElementById('reloadConfigBtn');
    el.saveConfigBtn = document.getElementById('saveConfigBtn');
    el.logFileSelect = document.getElementById('logFileSelect');
    el.logViewer = document.getElementById('logViewer');
    el.autoScrollCheck = document.getElementById('autoScrollCheck');
    el.liveLogCheck = document.getElementById('liveLogCheck');
    el.manualFilePath = document.getElementById('manualFilePath');
    el.browseFileBtn = document.getElementById('browseFileBtn');
    el.forceProcessCheck = document.getElementById('forceProcessCheck');
    el.addToFileListBtn = document.getElementById('addToFileListBtn');
    el.previewFileBtn = document.getElementById('previewFileBtn');
    el.previewResult = document.getElementById('previewResult');
    el.previewContent = document.getElementById('previewContent');
    el.validateScrapeBtn = document.getElementById('validateScrapeBtn');
    el.validateResult = document.getElementById('validateResult');
    el.validateContent = document.getElementById('validateContent');
    el.recursiveScanCheck = document.getElementById('recursiveScanCheck');
    el.scanDirBtn = document.getElementById('scanDirBtn');
    el.fileListPanel = document.getElementById('fileListPanel');
    el.selectedFilesList = document.getElementById('selectedFilesList');
    el.fileListCount = document.getElementById('fileListCount');
    el.selectAllFiles = document.getElementById('selectAllFiles');
    el.processSelectedBtn = document.getElementById('processSelectedBtn');
    el.downloaderList = document.getElementById('downloader-list');
    el.refreshDownloadersBtn = document.getElementById('refreshDownloadersBtn');
    el.downloaderConfigList = document.getElementById('downloader-config-list');
    el.addDownloaderConfigBtn = document.getElementById('addDownloaderConfigBtn');
    el.userList = document.getElementById('user-list');
    el.addUserBtn = document.getElementById('addUserBtn');
    el.apiKeyList = document.getElementById('api-key-list');
    el.addApiKeyBtn = document.getElementById('addApiKeyBtn');
    el.uploadProgressList = document.getElementById('upload-progress-list');
    el.uploadStatusDot = document.getElementById('uploadStatusDot');
    el.modalOverlay = document.getElementById('modalOverlay');
    el.modalTitle = document.getElementById('modalTitle');
    el.modalBody = document.getElementById('modalBody');
    el.modalClose = document.getElementById('modalClose');
    el.modalCancelBtn = document.getElementById('modalCancelBtn');
    el.modalFooter = document.getElementById('modalFooter');
    el.modalConfirmBtn = document.getElementById('modalConfirmBtn');
    el.toastContainer = document.getElementById('toastContainer');
    el.recentSearchInput = document.getElementById('recentSearchInput');
    el.recentSearchBtn = document.getElementById('recentSearchBtn');
    el.recentPrevBtn = document.getElementById('recentPrevBtn');
    el.recentNextBtn = document.getElementById('recentNextBtn');
    el.recentPage = document.getElementById('recentPage');
    el.recentTotalPages = document.getElementById('recentTotalPages');
    el.recentTotal = document.getElementById('recentTotal');
    el.recentPagination = document.getElementById('recentPagination');
    el.recentPageSize = document.getElementById('recentPageSize');
    el.taskSearchInput = document.getElementById('taskSearchInput');
    el.taskSearchBtn = document.getElementById('taskSearchBtn');
    el.taskPrevBtn = document.getElementById('taskPrevBtn');
    el.taskNextBtn = document.getElementById('taskNextBtn');
    el.taskPage = document.getElementById('taskPage');
    el.taskTotalPages = document.getElementById('taskTotalPages');
    el.taskTotal = document.getElementById('taskTotal');
    el.taskPagination = document.getElementById('taskPagination');
    el.taskPageSize = document.getElementById('taskPageSize');
    el.organizeProviderTabs = document.querySelectorAll('#organizeProviderTabs .tab');
    el.organizeTitle = document.getElementById('organizeTitle');
    el.organizeAvailableBadge = document.getElementById('organizeAvailableBadge');
    el.organizeRefreshBtn = document.getElementById('organizeRefreshBtn');
    el.organizeSourceInput = document.getElementById('organizeSourceInput');
    el.organizeTargetInput = document.getElementById('organizeTargetInput');
    el.organizeCountBtn = document.getElementById('organizeCountBtn');
    el.organizePreviewBtn = document.getElementById('organizePreviewBtn');
    el.organizeStartBtn = document.getElementById('organizeStartBtn');
    el.organizeCancelBtn = document.getElementById('organizeCancelBtn');
    el.organizeStatusBadge = document.getElementById('organizeStatusBadge');
    el.organizeCountText = document.getElementById('organizeCountText');
    el.organizeProgressBar = document.getElementById('organizeProgressBar');
    el.organizeProgressText = document.getElementById('organizeProgressText');
    el.organizeResultSuccess = document.getElementById('organizeResultSuccess');
    el.organizeResultFailed = document.getElementById('organizeResultFailed');
    el.organizeResultSkipped = document.getElementById('organizeResultSkipped');
    el.organizeResultTotal = document.getElementById('organizeResultTotal');
    el.organizeErrors = document.getElementById('organizeErrors');
    el.recycleEnabledBadge = document.getElementById('recycleEnabledBadge');
    el.recycleRefreshBtn = document.getElementById('recycleRefreshBtn');
    el.recycleScheduleText = document.getElementById('recycleScheduleText');
    el.recycleTableBody = document.getElementById('recycleTableBody');
    el.recycleLastResult = document.getElementById('recycleLastResult');
    el.rssStatusBadge = document.getElementById('rssStatusBadge');
    el.rssConfigBtn = document.getElementById('rssConfigBtn');
    el.rssRefreshBtn = document.getElementById('rssRefreshBtn');
    el.rssRunNowBtn = document.getElementById('rssRunNowBtn');
    el.rssSubtitleLine = document.getElementById('rssSubtitleLine');
    el.rssMeterTitle = document.getElementById('rssMeterTitle');
    el.rssPoolTab = document.getElementById('rssPoolTab');
    el.rssStatPool = document.getElementById('rss-stat-pool');
    el.rssStatComparing = document.getElementById('rss-stat-comparing');
    el.rssStatRapid = document.getElementById('rss-stat-rapid');
    el.rssStatLocked = document.getElementById('rss-stat-locked');
    el.rssStatUpload = document.getElementById('rss-stat-upload');
    el.rssStrategyLine = document.getElementById('rssStrategyLine');
    el.rssPoolProgressBar = document.getElementById('rssPoolProgressBar');
    el.rssLastRunLine = document.getElementById('rssLastRunLine');
    el.rssUploadHistoryLine = document.getElementById('rssUploadHistoryLine');
    el.rssSubTabs = document.querySelectorAll('#rssSubTabs .tab');
    el.rssPoolCard = document.getElementById('rssPoolCard');
    el.rssCandidatesCard = document.getElementById('rssCandidatesCard');
    el.rssPoolCountText = document.getElementById('rssPoolCountText');
    el.rssPoolTableBody = document.getElementById('rssPoolTableBody');
    el.rssPoolStageFilter = document.getElementById('rssPoolStageFilter');
    el.rssPoolSearchInput = document.getElementById('rssPoolSearchInput');
    el.rssCandVerdictFilter = document.getElementById('rssCandVerdictFilter');
    el.rssCandSearchInput = document.getElementById('rssCandSearchInput');
    el.rssCandSearchBtn = document.getElementById('rssCandSearchBtn');
    el.rssCandTableBody = document.getElementById('rssCandTableBody');
    el.rssCandPageInfo = document.getElementById('rssCandPageInfo');
    el.rssCandPrevBtn = document.getElementById('rssCandPrevBtn');
    el.rssCandNextBtn = document.getElementById('rssCandNextBtn');
    el.subRefreshBtn = document.getElementById('subRefreshBtn');
    el.subSearchAllBtn = document.getElementById('subSearchAllBtn');
    el.subAddBtn = document.getElementById('subAddBtn');
    el.subStatTotal = document.getElementById('sub-stat-total');
    el.subStatRunning = document.getElementById('sub-stat-running');
    el.subStatCompleted = document.getElementById('sub-stat-completed');
    el.subStatHits = document.getElementById('sub-stat-hits');
    el.subFilterTabs = document.querySelectorAll('#subFilterTabs .tab');
    el.subSearchInput = document.getElementById('subSearchInput');
    el.subGridContainer = document.getElementById('subGridContainer');
}

function bindEvents() {
    el.navItems.forEach(item => {
        item.addEventListener('click', () => switchPage(item.dataset.page));
    });
    el.taskTabs.forEach(tab => {
        tab.addEventListener('click', () => switchTaskTab(tab.dataset.tab));
    });
    el.refreshTasksBtn.addEventListener('click', loadTasks);
    el.clearFailedBtn.addEventListener('click', () => {
        showConfirm('清除失败记录', '确定要清除所有失败记录吗？此操作不可撤销。', clearAllFailedTasks);
    });
    el.retryAllBtn.addEventListener('click', () => {
        showConfirm('重试全部', '确定要重试所有失败的任务吗？', retryAllFailedTasks);
    });
    el.reloadConfigBtn.addEventListener('click', reloadConfig);
    el.saveConfigBtn.addEventListener('click', saveConfig);
    el.logFileSelect.addEventListener('change', loadLogContent);
    el.liveLogCheck.addEventListener('change', toggleLiveLog);
    el.browseFileBtn.addEventListener('click', browseFile);
    el.addToFileListBtn.addEventListener('click', addToFileList);
    el.previewFileBtn.addEventListener('click', previewFile);
    el.scanDirBtn.addEventListener('click', scanDirToFileList);
    el.validateScrapeBtn.addEventListener('click', validateScrape);
    el.selectAllFiles.addEventListener('change', toggleSelectAllFiles);
    el.processSelectedBtn.addEventListener('click', processSelectedFiles);
    el.refreshDownloadersBtn.addEventListener('click', loadDownloaders);
    if (el.addDownloaderConfigBtn) el.addDownloaderConfigBtn.addEventListener('click', showAddDownloaderModal);
    if (el.addUserBtn) el.addUserBtn.addEventListener('click', showAddUserModal);
    if (el.addApiKeyBtn) el.addApiKeyBtn.addEventListener('click', showAddApiKeyModal);
    el.organizeProviderTabs.forEach(tab => {
        tab.addEventListener('click', () => switchOrganizeProvider(tab.dataset.provider));
    });
    el.organizeRefreshBtn.addEventListener('click', loadOrganizeStatus);
    el.organizeCountBtn.addEventListener('click', countOrganizeFiles);
    el.organizePreviewBtn.addEventListener('click', () => runOrganize(true));
    el.organizeStartBtn.addEventListener('click', () => runOrganize(false));
    el.organizeCancelBtn.addEventListener('click', cancelOrganize);
    if (el.recycleRefreshBtn) el.recycleRefreshBtn.addEventListener('click', loadRecycleStatus);
    if (el.rssRefreshBtn) el.rssRefreshBtn.addEventListener('click', loadRssPickerAll);
    if (el.rssPoolStageFilter) el.rssPoolStageFilter.addEventListener('change', () => { state.rssPoolStage = el.rssPoolStageFilter.value; renderRssPoolTable(); });
    if (el.rssPoolSearchInput) el.rssPoolSearchInput.addEventListener('input', () => { state.rssPoolSearch = el.rssPoolSearchInput.value.trim().toLowerCase(); renderRssPoolTable(); });
    if (el.rssRunNowBtn) el.rssRunNowBtn.addEventListener('click', runRssPickerNow);
    if (el.rssConfigBtn) el.rssConfigBtn.addEventListener('click', showRssConfigModal);
    if (el.rssSubTabs) el.rssSubTabs.forEach(tab => {
        tab.addEventListener('click', () => switchRssSubTab(tab.dataset.tab));
    });
    if (el.rssCandVerdictFilter) el.rssCandVerdictFilter.addEventListener('change', () => {
        state.rssCandVerdict = el.rssCandVerdictFilter.value;
        state.rssCandPage = 1;
        loadRssCandidates();
    });
    if (el.rssCandSearchBtn) el.rssCandSearchBtn.addEventListener('click', () => {
        state.rssCandSearch = (el.rssCandSearchInput?.value || '').trim();
        state.rssCandPage = 1;
        loadRssCandidates();
    });
    if (el.rssCandSearchInput) el.rssCandSearchInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
            state.rssCandSearch = el.rssCandSearchInput.value.trim();
            state.rssCandPage = 1;
            loadRssCandidates();
        }
    });
    if (el.rssCandPrevBtn) el.rssCandPrevBtn.addEventListener('click', () => {
        if (state.rssCandPage > 1) { state.rssCandPage--; loadRssCandidates(); }
    });
    if (el.rssCandNextBtn) el.rssCandNextBtn.addEventListener('click', () => {
        state.rssCandPage++; loadRssCandidates();
    });
    if (el.subRefreshBtn) el.subRefreshBtn.addEventListener('click', loadSubscriptions);
    if (el.subSearchAllBtn) el.subSearchAllBtn.addEventListener('click', searchAllSubscriptionsNow);
    if (el.subAddBtn) el.subAddBtn.addEventListener('click', showAddSubscriptionModal);
    if (el.subFilterTabs) el.subFilterTabs.forEach(tab => tab.addEventListener('click', () => switchSubFilter(tab.dataset.state || '')));
    if (el.subSearchInput) el.subSearchInput.addEventListener('input', () => { state.subSearch = el.subSearchInput.value.trim(); renderSubscriptionsGrid(); });
    if (el.subGridContainer) el.subGridContainer.addEventListener('click', (e) => {
        const btn = e.target.closest('button[data-sub-action]');
        if (!btn || btn.disabled) return;
        const sid = btn.dataset.id;
        const act = btn.dataset.subAction;
        if (act === 'search') searchOneSubscriptionNow(sid);
        else if (act === 'hits') showSubscriptionHitsModal(sid);
        else if (act === 'edit') showEditSubscriptionModal(sid);
        else if (act === 'toggle') toggleSubscriptionState(sid);
        else if (act === 'delete') confirmDeleteSubscription(sid);
    });
    if (el.rssPoolTableBody) el.rssPoolTableBody.addEventListener('click', (e) => {
        const btn = e.target.closest('button[data-rss-action]');
        if (!btn || btn.disabled) return;
        const hash = btn.dataset.hash;
        const action = btn.dataset.rssAction;
        handleRssPoolAction(hash, action);
    });
    if (el.recycleTableBody) el.recycleTableBody.addEventListener('click', (e) => {
        const btn = e.target.closest('button[data-action]');
        if (!btn || btn.disabled) return;
        const provider = btn.dataset.provider;
        const action = btn.dataset.action;
        if (action === 'stats') refreshRecycleStats(provider);
        else if (action === 'dry') runRecycleClean(provider, true);
        else if (action === 'clear') confirmRecycleClean(provider);
    });
    el.modalClose.addEventListener('click', hideModal);
    el.modalCancelBtn.addEventListener('click', hideModal);
    el.modalOverlay.addEventListener('click', (e) => {
        if (e.target === el.modalOverlay) hideModal();
    });
    // 最近活动分页
    if (el.recentPageSize) el.recentPageSize.addEventListener('change', () => { state.recentPageSize = parseInt(el.recentPageSize.value); state.recentPage = 1; updateRecentActivity(); });
    if (el.recentPrevBtn) el.recentPrevBtn.addEventListener('click', () => { state.recentPage--; updateRecentActivity(); });
    if (el.recentNextBtn) el.recentNextBtn.addEventListener('click', () => { state.recentPage++; updateRecentActivity(); });
    if (el.recentSearchBtn) el.recentSearchBtn.addEventListener('click', () => {
        state.recentSearch = el.recentSearchInput.value.trim();
        state.recentPage = 1;
        updateRecentActivity();
    });
    if (el.recentSearchInput) el.recentSearchInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
            state.recentSearch = el.recentSearchInput.value.trim();
            state.recentPage = 1;
            updateRecentActivity();
        }
    });
    // 任务列表分页与搜索
    if (el.taskPageSize) el.taskPageSize.addEventListener('change', () => { state.taskPageSize = parseInt(el.taskPageSize.value); state.taskPage = 1; updateTaskList(); });
    if (el.taskPrevBtn) el.taskPrevBtn.addEventListener('click', () => { state.taskPage--; updateTaskList(); });
    if (el.taskNextBtn) el.taskNextBtn.addEventListener('click', () => { state.taskPage++; updateTaskList(); });
    if (el.taskSearchBtn) el.taskSearchBtn.addEventListener('click', () => {
        state.taskSearch = el.taskSearchInput.value.trim();
        state.taskPage = 1;
        updateTaskList();
    });
    if (el.taskSearchInput) el.taskSearchInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
            state.taskSearch = el.taskSearchInput.value.trim();
            state.taskPage = 1;
            updateTaskList();
        }
    });
}

function initKeyboardShortcuts() {
    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape') hideModal();
        if ((e.ctrlKey || e.metaKey) && e.key === 'r' && document.querySelector('#page-tasks.active')) {
            e.preventDefault();
            loadTasks();
        }
    });
}

function initMobileMenu() {
    const toggle = document.querySelector('.menu-toggle');
    const sidebar = document.querySelector('.sidebar');
    if (toggle && sidebar) {
        toggle.addEventListener('click', () => sidebar.classList.toggle('show'));
        document.addEventListener('click', (e) => {
            if (!sidebar.contains(e.target) && !toggle.contains(e.target)) {
                sidebar.classList.remove('show');
            }
        });
    }
}

async function loadInitialData() {
    await Promise.all([loadStatus(), loadConfig(), loadLogFiles(), loadDownloaders(), loadDownloaderConfigs(), loadUsers(), loadApiKeys()]);
    loadTasks();
}

function startAutoRefresh() {
    state.autoRefresh = setInterval(() => {
        if (!dashboardState.isConnected) {
            loadStatus();
        }
        if (document.querySelector('#page-tasks.active')) loadTasks();
        if (document.querySelector('#page-rss_picker.active')) { loadRssPickerStatus(); if (state.rssSubTab === 'pool') loadRssPool(); }
        if (document.querySelector('#page-subscriptions.active')) { loadSubscriptions(); }
        if (!dashboardState.isConnected) {
            if (document.querySelector('#page-dashboard.active')) updateRecentActivity();
        }
    }, 5000);
}

function switchPage(pageName) {
    el.navItems.forEach(item => item.classList.toggle('active', item.dataset.page === pageName));
    el.pages.forEach(page => {
        const isActive = page.id === `page-${pageName}`;
        if (isActive) {
            page.classList.remove('active');
            void page.offsetWidth;
        }
        page.classList.toggle('active', isActive);
    });
    const sidebar = document.querySelector('.sidebar');
    if (sidebar) sidebar.classList.remove('show');
    if (pageName === 'downloaders') loadDownloaderConfigs();
    if (pageName === 'users') { loadUsers(); loadApiKeys(); }
    if (pageName === 'organize') { loadOrganizeStatus(); loadRecycleStatus(); }
    if (pageName === 'rss_picker') { loadRssPickerAll(); }
    if (pageName === 'subscriptions') { loadSubscriptions(); }
}

function switchTaskTab(tabName) {
    state.currentTab = tabName;
    el.taskTabs.forEach(tab => tab.classList.toggle('active', tab.dataset.tab === tabName));
    el.clearFailedBtn.style.display = tabName === 'failed' ? 'inline-flex' : 'none';
    el.retryAllBtn.style.display = tabName === 'failed' ? 'inline-flex' : 'none';
    state.taskPage = 1;
    state.taskSearch = '';
    if (el.taskSearchInput) el.taskSearchInput.value = '';
    updateTaskList();
}

// ===== 状态 =====

async function loadStatus() {
    try {
        state.status = await loadStatusFromApi();
        updateStatusDisplay();
    } catch (e) { if (!e.message.includes('登录已过期')) console.error('加载状态失败:', e); }
}

function updateStatusDisplay() {
    const s = state.status;
    if (!s) return;
    el.statusDot.className = `status-dot ${s.is_running ? 'running' : 'stopped'}`;
    el.statusText.textContent = s.is_running ? '运行中' : '已停止';
    el.queueCount.textContent = s.queue_size;
    el.statQueue.textContent = s.queue_size;
    el.statProcessing.textContent = s.processing_count;
    el.statCompleted.textContent = s.completed_count;
    el.statFailed.textContent = s.failed_count;
}

// ===== 任务 =====

async function loadTasks() {
    try {
        state.tasks = await loadTasksFromApi();
        updateTaskList();
        updateRecentActivity();
    } catch (e) { if (!e.message.includes('登录已过期')) console.error('加载任务失败:', e); }
}

async function updateTaskList() {
    const tab = state.currentTab;
    const isLiveTab = tab === 'queued' || tab === 'processing';

    if (isLiveTab) {
        // 实时标签页（队列中/处理中）：使用 state 数据，无分页
        let files = [];
        let statusBadge = '';
        if (tab === 'queued') {
            files = state.tasks.queued.map(f => ({ path: f }));
            statusBadge = '<span class="badge badge-info">队列中</span>';
        } else {
            files = state.tasks.processing.map(f => ({ path: f }));
            statusBadge = '<span class="badge badge-warning">处理中</span>';
        }
        if (files.length === 0) {
            el.taskList.innerHTML = `<tr><td colspan="4"><div class="empty-state"><p>暂无数据</p></div></td></tr>`;
        } else {
            el.taskList.innerHTML = files.map(file => `<tr>
                <td class="col-path" style="font-family:monospace;font-size:0.8125rem">${escapeHtml(file.path)}</td>
                <td class="col-status">${statusBadge}</td>
                <td class="col-time" style="color:var(--text-muted)">-</td>
                <td class="col-actions"></td>
            </tr>`).join('');
        }
        if (el.taskPagination) el.taskPagination.style.display = 'none';
        return;
    }

    // 已完成/失败：使用分页 API
    try {
        const data = await loadTaskListPaginated(state.taskPage, state.taskPageSize, tab === 'failed' ? 'failed' : 'completed', state.taskSearch);
        const items = data.items || [];
        state.taskTotal = data.total || 0;

        if (items.length === 0) {
            el.taskList.innerHTML = `<tr><td colspan="4"><div class="empty-state"><p>暂无数据</p></div></td></tr>`;
        } else {
            const statusBadge = tab === 'completed'
                ? '<span class="badge badge-success">已完成</span>'
                : '<span class="badge badge-danger">失败</span>';
            el.taskList.innerHTML = items.map(file => `<tr>
                <td class="col-path" style="font-family:monospace;font-size:0.8125rem">${escapeHtml(file.path)}</td>
                <td class="col-status">${statusBadge}${file.error ? `<br><small style="color:var(--accent-danger)">${escapeHtml(file.error)}</small>` : ''}</td>
                <td class="col-time" style="color:var(--text-muted);font-size:0.8125rem">${formatRelativeTime(file.time)}</td>
                <td class="col-actions">${tab === 'failed' ? `<button class="btn btn-primary btn-sm" onclick="retryTask('${escapeHtml(file.path)}')">重试</button>
                    <button class="btn btn-danger btn-sm" onclick="confirmClearFailed('${escapeHtml(file.path)}')">清除</button>` : ''}</td>
            </tr>`).join('');
        }
        updateTaskPagination(data);
    } catch (e) {
        if (!e.message.includes('登录已过期')) {
            el.taskList.innerHTML = `<tr><td colspan="4"><div class="empty-state"><p>加载失败</p></div></td></tr>`;
        }
    }
}

function updateTaskPagination(data) {
    const total = data.total || 0;
    const page = data.page || 1;
    const pageSize = data.page_size || 20;
    const totalPages = Math.ceil(total / pageSize) || 1;
    if (el.taskTotal) el.taskTotal.textContent = total;
    if (el.taskPage) el.taskPage.textContent = page;
    if (el.taskTotalPages) el.taskTotalPages.textContent = totalPages;
    if (el.taskPrevBtn) el.taskPrevBtn.disabled = page <= 1;
    if (el.taskNextBtn) el.taskNextBtn.disabled = page >= totalPages;
    if (el.taskPagination) el.taskPagination.style.display = total > 0 ? 'flex' : 'none';
    state.taskPage = page;
}

function formatRelativeTime(isoTime) {
    if (!isoTime) return '';
    const now = Date.now();
    const then = new Date(isoTime).getTime();
    const diffMs = now - then;
    if (diffMs < 0) return '刚刚';
    const seconds = Math.floor(diffMs / 1000);
    if (seconds < 60) return '刚刚';
    const minutes = Math.floor(seconds / 60);
    if (minutes < 60) return `${minutes}分钟前`;
    const hours = Math.floor(minutes / 60);
    if (hours < 24) return `${hours}小时前`;
    const days = Math.floor(hours / 24);
    if (days < 30) return `${days}天前`;
    const months = Math.floor(days / 30);
    if (months < 12) return `${months}个月前`;
    return `${Math.floor(months / 12)}年前`;
}

async function updateRecentActivity() {
    try {
        const data = await loadRecentActivityPaginated(state.recentPage, state.recentPageSize, state.recentSearch);
        const items = data.items || [];
        state.recentTotal = data.total || 0;
        if (items.length === 0) {
            el.recentActivity.innerHTML = `<div class="empty-state"><p>暂无数据</p></div>`;
        } else {
            el.recentActivity.innerHTML = items.map((t, i) => `<div class="activity-item" style="animation-delay:${i * 30}ms">
                <div class="activity-dot ${t.status === 'completed' ? 'activity-dot-success' : 'activity-dot-danger'}"></div>
                <div class="activity-path" title="${escapeHtml(t.path)}">${escapeHtml(t.path)}</div>
                <div class="activity-status ${t.status === 'completed' ? 'activity-status-success' : 'activity-status-danger'}">${t.status === 'completed' ? '已完成' : '失败'}</div>
                <div class="activity-time">${formatRelativeTime(t.time)}</div>
            </div>`).join('');
        }
        updateRecentPagination(data);
    } catch (e) {
        if (!e.message.includes('登录已过期')) {
            el.recentActivity.innerHTML = `<div class="empty-state"><p>加载失败</p></div>`;
        }
    }
}

function updateRecentPagination(data) {
    const total = data.total || 0;
    const page = data.page || 1;
    const pageSize = data.page_size || 20;
    const totalPages = Math.ceil(total / pageSize) || 1;
    if (el.recentTotal) el.recentTotal.textContent = total;
    if (el.recentPage) el.recentPage.textContent = page;
    if (el.recentTotalPages) el.recentTotalPages.textContent = totalPages;
    if (el.recentPrevBtn) el.recentPrevBtn.disabled = page <= 1;
    if (el.recentNextBtn) el.recentNextBtn.disabled = page >= totalPages;
    if (el.recentPagination) el.recentPagination.style.display = total > 0 ? 'flex' : 'none';
    state.recentPage = page;
}

async function retryTask(filePath) {
    try {
        await retryTaskViaApi(filePath);
        showToast('已重试任务', 'success');
        loadTasks();
    } catch (e) { showToast(`重试失败: ${e.message}`, 'error'); }
}

function confirmClearFailed(filePath) {
    showConfirm('清除失败记录', `确定要清除该失败记录吗？`, async () => {
        try {
            await clearFailedTaskViaApi(filePath);
            showToast('已清除失败记录', 'success');
            loadTasks();
        } catch (e) { showToast(`清除失败: ${e.message}`, 'error'); }
    });
}

async function clearAllFailedTasks() {
    try {
        await clearAllFailedViaApi();
        showToast('已清除所有失败记录', 'success');
        loadTasks();
    } catch (e) { showToast(`清除失败: ${e.message}`, 'error'); }
}

async function retryAllFailedTasks() {
    try {
        const result = await retryAllFailedViaApi();
        showToast(`已重试 ${result.retried_count} 个任务`, 'success');
        loadTasks();
    } catch (e) { showToast(`重试失败: ${e.message}`, 'error'); }
}

// ===== 配置 =====

let _configCurrentSection = 'monitoring';
let _dbManualRules = [];
let _dbReleaseGroups = [];
let _dbLlmProviders = [];
let _dbRuntimeConfig = [];

async function loadConfig() {
    try {
        state.config = await loadConfigFromApi();
        await loadDbConfigs();
        renderConfigEditor();
    setupConfigNav();
    setupConfigSearch();
    updateConfigBadges();
    } catch (e) { if (!e.message.includes('登录已过期')) console.error('加载配置失败:', e); }
}

async function loadDbConfigs() {
    try {
        const [mr, rg, lp, rt] = await Promise.all([
            loadManualRulesFromApi(),
            loadReleaseGroupsFromApi(),
            loadLlmProvidersFromApi(),
            loadRuntimeConfigFromApi(),
        ]);
        _dbManualRules = mr.rules || [];
        _dbReleaseGroups = rg.groups || [];
        _dbLlmProviders = lp.providers || [];
        _dbRuntimeConfig = rt.configs || [];
        updateConfigBadges();
    } catch (e) { console.error('加载数据库配置失败:', e); }
}

function updateConfigBadges() {
    const mr = document.getElementById('mrCount');
    const rg = document.getElementById('rgCount');
    const lp = document.getElementById('lpCount');
    const rt = document.getElementById('rtCount');
    if (mr) mr.textContent = _dbManualRules.length;
    if (rg) rg.textContent = _dbReleaseGroups.length;
    if (lp) lp.textContent = _dbLlmProviders.length;
    if (rt) rt.textContent = _dbRuntimeConfig.length;
}

function setupConfigNav() {
    document.querySelectorAll('.cnav-item').forEach(item => {
        item.addEventListener('click', () => {
            document.querySelectorAll('.cnav-item').forEach(n => n.classList.remove('active'));
            item.classList.add('active');
            _configCurrentSection = item.dataset.section;
            renderConfigEditor();
        });
    });
}

function setupConfigSearch() {
    const input = document.getElementById('configSearchInput');
    if (!input) return;
    input.addEventListener('input', () => {
        const q = input.value.toLowerCase().trim();
        if (!q) {
            document.querySelectorAll('.config-field').forEach(f => f.style.display = '');
            return;
        }
        document.querySelectorAll('.config-field').forEach(f => {
            const label = f.querySelector('.config-field-label')?.textContent?.toLowerCase() || '';
            f.style.display = label.includes(q) ? '' : 'none';
        });
    });
}

function renderConfigEditor() {
    const section = _configCurrentSection;
    if (section.startsWith('__')) {
        renderDbConfigEditor(section);
        return;
    }
    renderIniConfigEditor(section);
}

function renderIniConfigEditor(section) {
    const config = state.config;
    if (!config || !config[section]) {
        el.configEditor.innerHTML = '<div class="config-empty"><span class="empty-icon">⌀</span><span>该配置节无数据</span></div>';
        return;
    }

    let html = `<div class="config-section"><div class="config-section-title">${getSectionLabel(section)}</div><div class="config-grid">`;
    for (const [k, v] of Object.entries(config[section])) {
        html += renderConfigField(section, k, v);
    }
    html += `</div></div>`;
    el.configEditor.innerHTML = html;

    document.querySelectorAll('#config-editor .toggle-track').forEach(track => {
        track.addEventListener('click', () => {
            const cb = document.getElementById(track.dataset.for);
            if (!cb) return;
            cb.checked = !cb.checked;
            track.classList.toggle('on', cb.checked);
            const label = document.getElementById(`${cb.id}-label`);
            if (label) label.textContent = cb.checked ? '是' : '否';
        });
    });
}

function getSectionLabel(section) {
    const labels = {
        'monitoring': '监控配置', 'tmdb': 'TMDB 配置', 'naming': '命名规则',
        'processing': '处理配置', 'logging': '日志配置',
        'hash_wash': '洗码（哈希规避）',
        'p123': '123云盘', 'cloud189': '天翼云盘', 'yun139': '139云盘',
        'recycle_clean': '回收站清理',
        'rss_picker': 'RSS 订阅池',
        'emos': 'Emby 云盘', 'telegram': 'Telegram', 'guessit': 'GuessIt 解析',
        'emya_db': 'Emby 数据库', 'downloaders': '下载器列表',
    };
    return labels[section] || section;
}

function renderConfigField(section, key, value) {
    const inputId = `cfg-${section}-${key}`;
    const inputName = `${section}.${key}`;
    const isSecret = ['password','token','secret','api_key','apikey'].some(s => key.toLowerCase().includes(s));

    let inputHtml;
    if (typeof value === 'boolean') {
        inputHtml = `<div class="toggle-wrap">
            <div class="toggle-track ${value ? 'on' : ''}" data-for="${inputId}">
                <div class="toggle-thumb"></div>
            </div>
            <input type="checkbox" id="${inputId}" name="${inputName}" ${value ? 'checked' : ''} style="display:none">
            <span class="toggle-label" id="${inputId}-label">${value ? '启用' : '禁用'}</span>
        </div>`;
    } else if (Array.isArray(value)) {
        inputHtml = `<input type="text" id="${inputId}" name="${inputName}" value="${escapeHtml(value.join(', '))}">`;
    } else if (typeof value === 'object' && value !== null) {
        inputHtml = `<textarea id="${inputId}" name="${inputName}">${escapeHtml(JSON.stringify(value, null, 2))}</textarea>`;
    } else if (isSecret) {
        inputHtml = `<input type="password" id="${inputId}" name="${inputName}" value="${escapeHtml(String(value))}" spellcheck="false">`;
    } else {
        inputHtml = `<input type="text" id="${inputId}" name="${inputName}" value="${escapeHtml(String(value))}" spellcheck="false">`;
    }

    return `<div class="config-field">
        <div class="config-field-label">${escapeHtml(key)} <code>${section}.${key}</code></div>
        ${inputHtml}
    </div>`;
}

function renderDbConfigEditor(section) {
    switch (section) {
        case '__manual_rules': return renderManualRules();
        case '__release_groups': return renderReleaseGroups();
        case '__llm_providers': return renderLlmProviders();
        case '__runtime': return renderRuntimeConfig();
    }
}

// ===== 手动规则 =====

function renderManualRules() {
    const rules = _dbManualRules;
    let html = `<div class="config-section"><div class="config-section-title">手动规则</div>`;
    if (rules.length === 0) {
        html += `<div class="config-empty"><span class="empty-icon">⌀</span><span>暂无规则</span></div>`;
    } else {
        html += `<div class="config-table-wrap"><table class="config-table">
            <thead><tr><th style="width:36px">#</th><th>规则内容</th><th style="width:60px">启用</th><th style="width:140px">操作</th></tr></thead><tbody>`;
        rules.forEach((r, i) => {
            html += `<tr>
                <td style="color:var(--text-muted);font-size:0.75rem">${i + 1}</td>
                <td><input type="text" class="mr-text" data-id="${r.id}" value="${escapeHtml(r.rule_text)}" style="font-family:monospace"></td>
                <td><input type="checkbox" class="mr-enabled" data-id="${r.id}" ${r.enabled ? 'checked' : ''} style="width:auto"></td>
                <td><div class="btn-cell">
                    <button class="save-btn" onclick="saveManualRule(${r.id})">保存</button>
                    <button class="del-btn" onclick="deleteManualRule(${r.id})">删除</button>
                </div></td>
            </tr>`;
        });
        html += `</tbody></table></div>`;
    }
    html += `<div class="add-row-bar">
        <input type="text" id="newMrText" placeholder="新规则内容..." style="flex:1;font-family:monospace">
        <button class="add-btn" onclick="addManualRule()">+ 添加</button>
    </div></div>`;
    el.configEditor.innerHTML = html;
}

async function addManualRule() {
    const input = document.getElementById('newMrText');
    const text = input?.value.trim();
    if (!text) return showToast('请输入规则内容', 'warning');
    try {
        await createManualRuleViaApi({ rule_text: text, enabled: true, sort_order: _dbManualRules.length });
        showToast('规则已添加', 'success');
        await loadDbConfigs();
        renderManualRules();
    } catch (e) { showToast(`添加失败: ${e.message}`, 'error'); }
}

window.addManualRule = addManualRule;

async function saveManualRule(id) {
    const textInput = document.querySelector(`.mr-text[data-id="${id}"]`);
    const enabledInput = document.querySelector(`.mr-enabled[data-id="${id}"]`);
    if (!textInput) return;
    try {
        await updateManualRuleViaApi(id, {
            rule_text: textInput.value,
            enabled: enabledInput?.checked ?? true,
            sort_order: 0,
        });
        showToast('规则已保存', 'success');
        await loadDbConfigs();
        renderManualRules();
    } catch (e) { showToast(`保存失败: ${e.message}`, 'error'); }
}

window.saveManualRule = saveManualRule;

async function deleteManualRule(id) {
    if (!confirm('确定删除此规则？')) return;
    try {
        await deleteManualRuleViaApi(id);
        showToast('规则已删除', 'success');
        await loadDbConfigs();
        renderManualRules();
    } catch (e) { showToast(`删除失败: ${e.message}`, 'error'); }
}

window.deleteManualRule = deleteManualRule;

// ===== 字幕组映射 =====

function renderReleaseGroups() {
    const groups = _dbReleaseGroups;
    let html = `<div class="config-section"><div class="config-section-title">字幕组映射</div>`;
    if (groups.length === 0) {
        html += `<div class="config-empty"><span class="empty-icon">⌀</span><span>暂无映射</span></div>`;
    } else {
        html += `<div class="config-table-wrap"><table class="config-table">
            <thead><tr><th>字幕组名称</th><th>类型</th><th style="width:140px">操作</th></tr></thead><tbody>`;
        groups.forEach(g => {
            html += `<tr>
                <td><input type="text" class="rg-name" data-id="${g.id}" value="${escapeHtml(g.group_name)}"></td>
                <td><select class="rg-type" data-id="${g.id}">
                    <option value="anime" ${g.content_type === 'anime' ? 'selected' : ''}>动画</option>
                    <option value="drama" ${g.content_type === 'drama' ? 'selected' : ''}>剧集</option>
                    <option value="movie" ${g.content_type === 'movie' ? 'selected' : ''}>电影</option>
                </select></td>
                <td><div class="btn-cell">
                    <button class="save-btn" onclick="saveReleaseGroup(${g.id})">保存</button>
                    <button class="del-btn" onclick="deleteReleaseGroup(${g.id})">删除</button>
                </div></td>
            </tr>`;
        });
        html += `</tbody></table></div>`;
    }
    html += `<div class="add-row-bar">
        <input type="text" id="newRgName" placeholder="字幕组名称..." style="flex:1">
        <select id="newRgType">
            <option value="anime">动画</option>
            <option value="drama">剧集</option>
            <option value="movie">电影</option>
        </select>
        <button class="add-btn" onclick="addReleaseGroup()">+ 添加</button>
    </div></div>`;
    el.configEditor.innerHTML = html;
}

async function addReleaseGroup() {
    const name = document.getElementById('newRgName')?.value.trim();
    const type = document.getElementById('newRgType')?.value;
    if (!name) return showToast('请输入字幕组名称', 'warning');
    try {
        await createReleaseGroupViaApi({ group_name: name, content_type: type });
        showToast('映射已添加', 'success');
        await loadDbConfigs();
        renderReleaseGroups();
    } catch (e) { showToast(`添加失败: ${e.message}`, 'error'); }
}

window.addReleaseGroup = addReleaseGroup;

async function saveReleaseGroup(id) {
    const nameInput = document.querySelector(`.rg-name[data-id="${id}"]`);
    const typeSelect = document.querySelector(`.rg-type[data-id="${id}"]`);
    if (!nameInput) return;
    try {
        await updateReleaseGroupViaApi(id, {
            group_name: nameInput.value,
            content_type: typeSelect.value,
        });
        showToast('映射已保存', 'success');
        await loadDbConfigs();
        renderReleaseGroups();
    } catch (e) { showToast(`保存失败: ${e.message}`, 'error'); }
}

window.saveReleaseGroup = saveReleaseGroup;

async function deleteReleaseGroup(id) {
    if (!confirm('确定删除此映射？')) return;
    try {
        await deleteReleaseGroupViaApi(id);
        showToast('映射已删除', 'success');
        await loadDbConfigs();
        renderReleaseGroups();
    } catch (e) { showToast(`删除失败: ${e.message}`, 'error'); }
}

window.deleteReleaseGroup = deleteReleaseGroup;

// ===== LLM 提供商 =====

function renderLlmProviders() {
    const providers = _dbLlmProviders;
    let html = `<div class="config-section"><div class="config-section-title">LLM 提供商</div>`;
    if (providers.length === 0) {
        html += `<div class="config-empty"><span class="empty-icon">⌀</span><span>暂无提供商</span></div>`;
    } else {
        html += `<div class="config-table-wrap"><table class="config-table">
            <thead><tr><th class="col-name">名称</th><th class="col-url">API URL</th><th class="col-key">API Key</th><th class="col-model">模型</th><th class="col-num">权重</th><th class="col-num">超时</th><th class="col-check">启用</th><th class="col-actions">操作</th></tr></thead><tbody>`;
        providers.forEach(p => {
            const keyPlaceholder = p.has_key ? '已设置，留空不变' : '未设置';
            html += `<tr>
                <td><input class="lp-name" data-id="${p.id}" value="${escapeHtml(p.name)}" style="width:85px"></td>
                <td><input class="lp-url" data-id="${p.id}" value="${escapeHtml(p.api_url)}" style="font-family:monospace"></td>
                <td><input class="lp-apikey" data-id="${p.id}" value="" placeholder="${keyPlaceholder}" type="password"></td>
                <td><input class="lp-model" data-id="${p.id}" value="${escapeHtml(p.model || '')}" style="width:85px"></td>
                <td><input class="lp-weight" data-id="${p.id}" value="${p.weight}" type="number" min="0"></td>
                <td><input class="lp-timeout" data-id="${p.id}" value="${p.timeout}" type="number" min="1"></td>
                <td class="col-check"><input class="lp-enabled" data-id="${p.id}" type="checkbox" ${p.enabled ? 'checked' : ''}></td>
                <td><div class="btn-cell">
                    <button class="save-btn" onclick="saveLlmProvider(${p.id})">保存</button>
                    <button class="del-btn" onclick="deleteLlmProvider(${p.id})">删除</button>
                </div></td>
            </tr>`;
        });
        html += `</tbody></table></div>`;
    }
    html += `<div class="add-row-bar">
        <input type="text" id="newLpName" placeholder="名称..." style="width:90px">
        <input type="text" id="newLpUrl" placeholder="API URL..." style="font-family:monospace">
        <input type="password" id="newLpApiKey" placeholder="API Key...">
        <input type="text" id="newLpModel" placeholder="模型..." style="width:90px">
        <button class="add-btn" onclick="addLlmProvider()">+ 添加</button>
    </div></div>`;
    el.configEditor.innerHTML = html;
}

async function addLlmProvider() {
    const name = document.getElementById('newLpName')?.value.trim();
    const url = document.getElementById('newLpUrl')?.value.trim();
    const key = document.getElementById('newLpApiKey')?.value.trim();
    if (!name || !url) return showToast('请填写名称和 API URL', 'warning');
    try {
        await createLlmProviderViaApi({ name, api_url: url, api_key: key || '', model: document.getElementById('newLpModel')?.value.trim() || '' });
        showToast('提供商已添加', 'success');
        await loadDbConfigs();
        renderLlmProviders();
    } catch (e) { showToast(`添加失败: ${e.message}`, 'error'); }
}

window.addLlmProvider = addLlmProvider;

async function saveLlmProvider(id) {
    const g = (cls) => document.querySelector(`.${cls}[data-id="${id}"]`);
    try {
        await updateLlmProviderViaApi(id, {
            name: g('lp-name')?.value || '',
            api_url: g('lp-url')?.value || '',
            api_key: g('lp-apikey')?.value || '',
            model: g('lp-model')?.value || '',
            enabled: g('lp-enabled')?.checked ?? true,
            weight: parseInt(g('lp-weight')?.value) || 1,
            timeout: parseInt(g('lp-timeout')?.value) || 30,
            max_retries: 2,
        });
        showToast('提供商已保存', 'success');
        await loadDbConfigs();
        renderLlmProviders();
    } catch (e) { showToast(`保存失败: ${e.message}`, 'error'); }
}

window.saveLlmProvider = saveLlmProvider;

async function deleteLlmProvider(id) {
    if (!confirm('确定删除此提供商？')) return;
    try {
        await deleteLlmProviderViaApi(id);
        showToast('提供商已删除', 'success');
        await loadDbConfigs();
        renderLlmProviders();
    } catch (e) { showToast(`删除失败: ${e.message}`, 'error'); }
}

window.deleteLlmProvider = deleteLlmProvider;

// ===== 运行时配置 =====

function renderRuntimeConfig() {
    const configs = _dbRuntimeConfig;
    let html = `<div class="config-section"><div class="config-section-title">运行时配置</div>`;
    if (configs.length === 0) {
        html += `<div class="config-empty"><span class="empty-icon">⌀</span><span>暂无配置项</span></div>`;
    } else {
        html += `<div class="config-table-wrap"><table class="config-table">
            <thead><tr><th>配置键</th><th>值</th><th>说明</th><th style="width:90px">操作</th></tr></thead><tbody>`;
        configs.forEach(c => {
            html += `<tr>
                <td style="font-family:monospace;font-size:0.75rem;color:var(--text-muted)">${escapeHtml(c.key)}</td>
                <td><input class="rt-value" data-key="${escapeHtml(c.key)}" value="${escapeHtml(c.value || '')}" style="font-family:monospace"></td>
                <td style="font-size:0.75rem;color:var(--text-muted)">${escapeHtml(c.description || '')}</td>
                <td><div class="btn-cell"><button class="save-btn" onclick="saveRuntimeConfig('${escapeHtml(c.key)}')">保存</button></div></td>
            </tr>`;
        });
        html += `</tbody></table></div>`;
    }
    html += `</div>`;
    el.configEditor.innerHTML = html;
}

async function saveRuntimeConfig(key) {
    const input = document.querySelector(`.rt-value[data-key="${CSS.escape(key)}"]`);
    if (!input) return;
    try {
        await updateRuntimeConfigViaApi(key, { value: input.value });
        showToast('配置已保存', 'success');
        await loadDbConfigs();
        renderRuntimeConfig();
    } catch (e) { showToast(`保存失败: ${e.message}`, 'error'); }
}

window.saveRuntimeConfig = saveRuntimeConfig;

// ===== 保存 / 重新加载 INI 配置 =====

async function reloadConfig() {
    try {
        await reloadConfigViaApi();
        await loadConfig();
        showToast('配置已重新加载', 'success');
    } catch (e) { showToast(`重新加载失败: ${e.message}`, 'error'); }
}

async function saveConfig() {
    const inputs = el.configEditor.querySelectorAll('[name]');
    const sections = {};

    inputs.forEach(input => {
        const [section, ...keyParts] = input.name.split('.');
        const key = keyParts.join('.');
        if (!sections[section]) sections[section] = {};
        let value = input.value;
        if (input.type === 'checkbox') {
            value = input.checked;
        } else if (!isNaN(Number(value)) && value.trim() !== '') {
            const num = Number(value);
            if (Number.isFinite(num)) value = num;
        }
        sections[section][key] = value;
    });

    let successCount = 0;
    let failCount = 0;
    for (const [section, data] of Object.entries(sections)) {
        try {
            const current = state.config[section] || {};
            const changed = {};
            for (const k of Object.keys(data)) {
                if (JSON.stringify(data[k]) !== JSON.stringify(current[k])) {
                    changed[k] = data[k];
                }
            }
            if (Object.keys(changed).length === 0) { successCount++; continue; }
            await saveConfigToApi(section, changed);
            await loadConfig();
            successCount++;
        } catch (e) {
            console.error(`保存配置节 ${section} 失败:`, e);
            failCount++;
        }
    }

    if (failCount === 0) {
        showToast(`配置已保存（${successCount} 节）`, 'success');
    } else {
        showToast(`保存完成: ${successCount} 节成功, ${failCount} 节失败`, 'warning');
    }
}

// ===== 日志 =====

async function loadLogFiles() {
    try {
        const result = await loadLogFilesFromApi();
        el.logFileSelect.innerHTML = '<option value="">选择日志文件</option>' +
            (result.files || []).map(f => `<option value="${f}">${f}</option>`).join('');
        if (result.current) {
            el.logFileSelect.value = result.current;
            loadLogContent();
        }
    } catch (e) { if (!e.message.includes('登录已过期')) console.error('加载日志文件列表失败:', e); }
}

async function loadLogContent() {
    const filename = el.logFileSelect.value;
    if (!filename) return;
    try {
        const text = await loadLogContentFromApi(filename);
        el.logViewer.innerHTML = text.split('\n').map(line =>
            `<div class="${classifyLogLine(line)}">${escapeHtml(line)}</div>`
        ).join('');
        if (el.autoScrollCheck.checked) el.logViewer.scrollTop = el.logViewer.scrollHeight;
    } catch (e) { showToast(`加载日志失败: ${e.message}`, 'error'); }
}

function toggleLiveLog() {
    const filename = el.logFileSelect.value;
    if (!filename) return;
    if (el.liveLogCheck.checked) startLiveLog(filename);
    else stopLiveLog();
}

function startLiveLog(filename) {
    const token = getAuthToken();
    const wsUrl = `${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}/api/logs/ws/${encodeURIComponent(filename)}`;
    state.logWebSocket = new WebSocket(wsUrl);
    state.logWebSocket.onopen = () => {
        if (token) state.logWebSocket.send(JSON.stringify({ type: 'auth', token }));
    };
    state.logWebSocket.onmessage = (event) => {
        const data = JSON.parse(event.data);
        if (data.type === 'log') {
            el.logViewer.innerHTML += `<div class="${classifyLogLine(data.content)}">${escapeHtml(data.content)}</div>`;
            if (el.autoScrollCheck.checked) el.logViewer.scrollTop = el.logViewer.scrollHeight;
        }
    };
    state.logWebSocket.onerror = () => {
        showToast('WebSocket 连接失败', 'error');
        el.liveLogCheck.checked = false;
    };
    state.logWebSocket.onclose = () => { state.logWebSocket = null; };
}

function stopLiveLog() {
    if (state.logWebSocket) { state.logWebSocket.close(); state.logWebSocket = null; }
}

// ===== 手动处理 =====

async function browseFile() {
    try {
        const result = await browsePathFromApi(el.manualFilePath.value);
        showBrowseModal(result);
    } catch (e) { showToast(`浏览失败: ${e.message}`, 'error'); }
}

function showBrowseModal(data) {
    const titleEl = document.getElementById('modalTitle');
    if (titleEl) titleEl.textContent = '选择文件';

    let html = `<div class="file-browser"><div class="file-browser-header">
        ${data.parent ? `<button class="btn btn-secondary btn-sm" data-path="${escapeHtml(data.parent)}" data-type="parent">..</button>` : ''}
        <div class="file-browser-path">${escapeHtml(data.path) || '常用目录'}</div>
        ${data.path ? `<button class="btn btn-primary btn-sm" data-path="${escapeHtml(data.path)}" data-type="select-current">选择当前目录</button>` : ''}
    </div><div class="file-list">`;

    const joinBrowsePath = (base, name) => {
        if (!base) return name;
        return base.endsWith('/') ? `${base}${name}` : `${base}/${name}`;
    };
    const dirs = data.directories || [];
    const files = data.files || [];
    if (dirs.length === 0 && files.length === 0) {
        html += '<div style="padding:20px;text-align:center;color:var(--text-muted)">当前目录为空</div>';
    }
    dirs.forEach(dir => {
        const fullPath = joinBrowsePath(data.path, dir);
        html += `<div class="file-item" data-path="${escapeHtml(fullPath)}" data-type="dir">
            <svg class="file-icon folder" viewBox="0 0 24 24" fill="currentColor"><path d="M10 4H4a2 2 0 00-2 2v12a2 2 0 002 2h16a2 2 0 002-2V8a2 2 0 00-2-2h-8l-2-2z"/></svg>
            <span>${escapeHtml(dir)}</span>
        </div>`;
    });

    files.forEach(file => {
        const isVideo = ['.mp4','.mkv','.avi','.mov','.wmv','.flv'].includes(file.extension);
        const fullPath = joinBrowsePath(data.path, file.name);
        html += `<div class="file-item" data-path="${escapeHtml(fullPath)}" data-type="file">
            <svg class="file-icon ${isVideo ? 'video' : ''}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
                <path d="M14 2H6a2 2 0 00-2 2v16a2 2 0 002 2h12a2 2 0 002-2V8z"/><polyline points="14 2 14 8 20 8"/>
            </svg>
            <span>${escapeHtml(file.name)}</span>
            <small style="color:var(--text-muted);margin-left:auto">${formatSize(file.size)}</small>
        </div>`;
    });

    html += '</div></div>';
    const body = document.getElementById('modalBody');
    if (body) {
        body.innerHTML = html;
        const fileList = body.querySelector('.file-list');
        if (fileList) {
            fileList.addEventListener('click', onFileListClick);
        }
        const parentBtn = body.querySelector('[data-type="parent"]');
        if (parentBtn) {
            parentBtn.addEventListener('click', () => browsePath(parentBtn.dataset.path));
        }
        const selectDirBtn = body.querySelector('[data-type="select-current"]');
        if (selectDirBtn) {
            selectDirBtn.addEventListener('click', () => selectFile(selectDirBtn.dataset.path));
        }
    }
    const footer = document.getElementById('modalFooter');
    if (footer) footer.style.display = 'none';
    showModal();
}

function onFileListClick(e) {
    const item = e.target.closest('.file-item');
    if (!item || !item.dataset.path) return;
    const path = item.dataset.path;
    if (item.dataset.type === 'dir') {
        browsePath(path);
    } else {
        selectFile(path);
    }
}

async function browsePath(path) {
    try {
        const result = await browsePathFromApi(path);
        showBrowseModal(result);
    } catch (e) { showToast(`浏览失败: ${e.message}`, 'error'); }
}

function selectFile(path) {
    el.manualFilePath.value = path;
    hideModal();
}

function addToFileList() {
    const path = el.manualFilePath.value.trim();
    if (!path) { showToast('请输入文件路径', 'warning'); return; }
    if (state.selectedFiles.some(f => f.path === path)) {
        showToast('文件已存在列表中', 'warning');
        return;
    }
    state.selectedFiles.push({ path, checked: true });
    renderFileList();
    showToast('已添加到列表', 'success');
}

function removeFromFileList(index) {
    state.selectedFiles.splice(index, 1);
    renderFileList();
}

function renderFileList() {
    if (state.selectedFiles.length === 0) {
        el.fileListPanel.style.display = 'none';
        return;
    }
    el.fileListPanel.style.display = 'block';
    el.selectedFilesList.innerHTML = state.selectedFiles.map((f, i) =>
        `<tr>
            <td><input type="checkbox" class="file-checkbox" data-index="${i}" ${f.checked ? 'checked' : ''}></td>
            <td style="font-family:var(--font-mono);font-size:13px">${escapeHtml(f.path)}</td>
            <td><button class="btn btn-danger btn-sm" onclick="removeFromFileList(${i})">移除</button></td>
        </tr>`
    ).join('');
    el.fileListCount.textContent = `共 ${state.selectedFiles.length} 个文件`;

    el.selectedFilesList.querySelectorAll('.file-checkbox').forEach(cb => {
        cb.addEventListener('change', () => {
            const idx = parseInt(cb.dataset.index);
            if (!isNaN(idx) && state.selectedFiles[idx]) {
                state.selectedFiles[idx].checked = cb.checked;
            }
        });
    });
}

async function previewFile() {
    const filePath = el.manualFilePath.value.trim();
    if (!filePath) { showToast('请输入文件路径', 'warning'); return; }
    setButtonLoading(el.previewFileBtn, true);
    try {
        const result = await previewFileViaApi(filePath);
        if (result.success) {
            el.previewResult.style.display = 'block';
            el.previewContent.innerHTML = `
                <div class="form-group"><label class="form-label">原始名称</label>
                    <div style="font-family:monospace">${escapeHtml(result.original_name)}</div></div>
                <div class="form-group"><label class="form-label">建议名称</label>
                    <div style="font-family:monospace;color:var(--accent-primary)">${escapeHtml(result.suggested_name || '无法生成')}</div></div>
                <div class="form-group"><label class="form-label">媒体类型</label>
                    <span class="badge badge-info">${result.media_type || '未知'}</span></div>
                <div class="form-group"><label class="form-label">元数据</label>
                    <pre style="background:var(--bg-primary);padding:12px;border-radius:8px;overflow-x:auto">${JSON.stringify(result.metadata, null, 2)}</pre></div>`;
        } else {
            el.previewResult.style.display = 'block';
            el.previewContent.innerHTML = `<div style="color:var(--accent-danger)">${escapeHtml(result.error)}</div>`;
        }
    } catch (e) { showToast(`预览失败: ${e.message}`, 'error'); }
    finally { setButtonLoading(el.previewFileBtn, false); }
}

async function validateScrape() {
    const filePath = el.manualFilePath.value.trim();
    if (!filePath) { showToast('请输入文件路径', 'warning'); return; }
    setButtonLoading(el.validateScrapeBtn, true);
    el.validateResult.style.display = 'none';
    try {
        const result = await validateScrapeViaApi(filePath);
        el.validateResult.style.display = 'block';
        if (result.success) {
            const icon = result.tmdb_matched ? '✅' : '❌';
            const typeLabel = { tv: '电视剧', movie: '电影' }[result.media_type] || result.media_type || '未知';
            el.validateContent.innerHTML = `
                <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px">
                    <div class="form-group"><label class="form-label">原始文件名</label>
                        <div style="font-family:monospace;word-break:break-all">${escapeHtml(result.original_name)}</div></div>
                    <div class="form-group"><label class="form-label">识别标题</label>
                        <div style="font-size:16px;font-weight:600">${icon} ${escapeHtml(result.title || '未能识别')}</div></div>
                    <div class="form-group"><label class="form-label">年份</label>
                        <div>${result.year || '-'}</div></div>
                    <div class="form-group"><label class="form-label">媒体类型</label>
                        <span class="badge badge-info">${typeLabel}</span></div>
                    ${result.season ? `<div class="form-group"><label class="form-label">季</label><div>${result.season}</div></div>` : ''}
                    ${result.episode ? `<div class="form-group"><label class="form-label">集</label><div>${result.episode}</div></div>` : ''}
                    ${result.episode_title ? `<div class="form-group" style="grid-column:1/-1"><label class="form-label">集标题</label><div>${escapeHtml(result.episode_title)}</div></div>` : ''}
                    ${result.quality_tags ? `<div class="form-group"><label class="form-label">质量标签</label><div>${escapeHtml(result.quality_tags)}</div></div>` : ''}
                    ${result.release_group ? `<div class="form-group"><label class="form-label">发布组</label><div>${escapeHtml(result.release_group)}</div></div>` : ''}
                    <div class="form-group"><label class="form-label">TMDB刮削</label>
                        <span class="badge ${result.tmdb_matched ? 'badge-success' : 'badge-danger'}">${result.tmdb_matched ? '成功' : '失败'}</span></div>
                    ${result.confidence ? `<div class="form-group"><label class="form-label">匹配分数</label><div>${(result.confidence * 100).toFixed(1)}%</div></div>` : ''}
                    ${result.suggested_name ? `<div class="form-group" style="grid-column:1/-1">
                        <label class="form-label">建议命名</label>
                        <div style="font-family:monospace;color:var(--accent-primary);word-break:break-all">${escapeHtml(result.suggested_name)}</div></div>` : ''}
                    ${result.suggested_path ? `<div class="form-group" style="grid-column:1/-1">
                        <label class="form-label">建议路径</label>
                        <div style="font-family:monospace;color:var(--text-muted);font-size:13px;word-break:break-all">${escapeHtml(result.suggested_path)}</div></div>` : ''}
                </div>
                ${result.tmdb_info ? `
                <div style="margin-top:16px;padding:12px;background:var(--bg-primary);border-radius:8px">
                    <div style="font-weight:600;margin-bottom:8px">TMDB 匹配详情</div>
                    <div style="display:grid;grid-template-columns:1fr 1fr;gap:8px;font-size:13px">
                        <div><label style="color:var(--text-muted)">ID</label><div>${result.tmdb_info.id}</div></div>
                        <div><label style="color:var(--text-muted)">原始标题</label><div>${escapeHtml(result.tmdb_info.original_title || '-')}</div></div>
                        <div style="grid-column:1/-1"><label style="color:var(--text-muted)">简介</label>
                            <div>${escapeHtml(result.tmdb_info.overview || '暂无')}</div></div>
                    </div>
                </div>` : ''}`;
        } else {
            el.validateContent.innerHTML = `<div style="color:var(--accent-danger)">${escapeHtml(result.error)}</div>`;
        }
    } catch (e) { showToast(`验证失败: ${e.message}`, 'error'); }
    finally { setButtonLoading(el.validateScrapeBtn, false); }
}

async function scanDirToFileList() {
    const dirPath = el.manualFilePath.value.trim();
    if (!dirPath) { showToast('请输入目录路径', 'warning'); return; }
    setButtonLoading(el.scanDirBtn, true);
    try {
        const result = await scanDirectoryViaApi(dirPath, el.recursiveScanCheck.checked);
        if (!result.files || result.files.length === 0) {
            showToast('未找到视频文件', 'warning');
            return;
        }
        const newFiles = result.files.map(f => ({ path: f, checked: true }));
        const existingPaths = new Set(state.selectedFiles.map(f => f.path));
        const added = [];
        for (const f of newFiles) {
            if (!existingPaths.has(f.path)) {
                state.selectedFiles.push(f);
                added.push(f);
            }
        }
        renderFileList();
        showToast(`找到 ${result.files.length} 个视频文件，新增 ${added.length} 个`, 'success');
    } catch (e) { showToast(`扫描失败: ${e.message}`, 'error'); }
    finally { setButtonLoading(el.scanDirBtn, false); }
}

function toggleSelectAllFiles() {
    const checked = el.selectAllFiles.checked;
    state.selectedFiles.forEach(f => f.checked = checked);
    document.querySelectorAll('#selectedFilesList .file-checkbox').forEach(cb => cb.checked = checked);
}

async function processSelectedFiles() {
    const checked = state.selectedFiles.filter(f => f.checked);
    let files = checked.map(f => f.path);
    if (files.length === 0) {
        const singlePath = el.manualFilePath.value.trim();
        if (singlePath) {
            files = [singlePath];
        } else {
            showToast('请选择要处理的文件，或输入文件路径', 'warning');
            return;
        }
    }
    setButtonLoading(el.processSelectedBtn, true);
    try {
        const result = await processBatchViaApi(files);
        showToast(result.message, 'success');
        if (result.success) {
            state.selectedFiles = [];
            renderFileList();
            loadTasks();
        }
    } catch (e) { showToast(`批量处理失败: ${e.message}`, 'error'); }
    finally { setButtonLoading(el.processSelectedBtn, false); }
}

// ===== 下载器 =====

async function loadDownloaders() {
    try {
        const result = await loadDownloadersFromApi();
        const config = await loadConfigFromApi();
        const nameMap = {};
        if (config) {
            Object.keys(config)
                .filter(k => k.startsWith('downloader.'))
                .forEach(k => {
                    const sec = config[k];
                    const type = sec.type || k.replace('downloader.', '');
                    if (sec.name) nameMap[type] = sec.name;
                });
        }
        if (!result.downloaders || result.downloaders.length === 0) {
            el.downloaderList.innerHTML = `<tr><td colspan="3"><div class="empty-state"><p>暂无下载器</p></div></td></tr>`;
            return;
        }
        el.downloaderList.innerHTML = result.downloaders.map(d => `<tr>
            <td>${escapeHtml(nameMap[d.type] || d.name)}</td>
            <td>${escapeHtml(d.type)}</td>
            <td><span class="badge ${d.connected ? 'badge-success' : 'badge-danger'}">${d.connected ? '已连接' : '未连接'}</span></td>
        </tr>`).join('');
    } catch (e) { if (!e.message.includes('登录已过期')) console.error('加载下载器失败:', e); }
    try {
        await loadDownloaderConfigs();
    } catch (e) { /* ignore */ }
}

// ===== 下载器配置管理（INI 中的 downloader.* 节）=====

async function loadDownloaderConfigs() {
    try {
        const config = await loadConfigFromApi();
        const downloaders = Object.keys(config || {})
            .filter(k => k.startsWith('downloader.'))
            .map(k => ({ section: k, type: k.replace('downloader.', ''), ...config[k] }));
        renderDownloaderConfigs(downloaders);
    } catch (e) {
        if (!e.message.includes('登录已过期')) console.error('加载下载器配置失败:', e);
    }
}

const RPC_PATHS = { aria2:'/jsonrpc', qbittorrent:'/api/v2', transmission:'/transmission/rpc', rtorrent:'/RPC2', deluge:'/json' };

function renderDownloaderConfigs(downloaders) {
    if (!downloaders.length) {
        el.downloaderConfigList.innerHTML = `<tr><td colspan="7"><div class="empty-state"><p>暂无配置</p></div></td></tr>`;
        return;
    }
    el.downloaderConfigList.innerHTML = downloaders.map(d => {
        const name = d.name || d.type || d.section.replace('downloader.', '');
        const type = d.type || d.section.replace('downloader.', '');
        const host = d.host || '-';
        const port = d.port || '-';
        const user = d.username || '-';
        const rpc = d.rpc_url || (host !== '-' && port !== '-' ? `http://${host}:${port}${RPC_PATHS[type] || ''}` : '-');
        return `<tr>
            <td><strong>${escapeHtml(name)}</strong></td>
            <td>${escapeHtml(type)}</td>
            <td>${escapeHtml(host)}</td>
            <td>${escapeHtml(port)}</td>
            <td>${escapeHtml(user)}</td>
            <td style="font-size:0.75rem;font-family:monospace;max-width:220px;overflow:hidden;text-overflow:ellipsis">${escapeHtml(rpc)}</td>
            <td><div class="btn-cell">
                <button class="save-btn" onclick='editDownloaderConfig(${JSON.stringify(d).replace(/'/g,"&#39;")})'>编辑</button>
                <button class="del-btn" onclick="deleteDownloaderConfig('${escapeHtml(d.section)}')">删除</button>
            </div></td>
        </tr>`;
    }).join('');
}

function editDownloaderConfig(data) {
    const section = data.section;
    const type = data.type || section.replace('downloader.', '');
    el.modalTitle.textContent = '编辑下载器 — ' + type;
    el.modalBody.innerHTML = `
        <form id="downloaderForm" onsubmit="return false">
            <div class="form-group">
                <label class="form-label">类型</label>
                <select id="dlType" class="form-input">
                    <option value="aria2" ${type==='aria2'?'selected':''}>Aria2</option>
                    <option value="qbittorrent" ${type==='qbittorrent'?'selected':''}>qBittorrent</option>
                    <option value="transmission" ${type==='transmission'?'selected':''}>Transmission</option>
                    <option value="rtorrent" ${type==='rtorrent'?'selected':''}>rTorrent</option>
                    <option value="deluge" ${type==='deluge'?'selected':''}>Deluge</option>
                </select>
            </div>
            <div class="form-group">
                <label class="form-label">名称（标识）</label>
                <input type="text" id="dlName" class="form-input" value="${escapeHtml(data.name||'')}" placeholder="My QBit">
            </div>
            <div class="form-group">
                <label class="form-label">主机地址</label>
                <input type="text" id="dlHost" class="form-input" value="${escapeHtml(data.host||'')}" placeholder="localhost">
            </div>
            <div class="form-group">
                <label class="form-label">端口</label>
                <input type="text" id="dlPort" class="form-input" value="${escapeHtml(data.port||'')}" placeholder="6800">
            </div>
            <div class="form-group">
                <label class="form-label">用户名</label>
                <input type="text" id="dlUser" class="form-input" value="${escapeHtml(data.username||'')}" placeholder="">
            </div>
            <div class="form-group">
                <label class="form-label">密码</label>
                <input type="password" id="dlPass" class="form-input" value="${escapeHtml(data.password||'')}" placeholder="">
            </div>
            <div class="form-group">
                <label class="form-label">RPC URL（可选，留空自动拼接）</label>
                <input type="text" id="dlRpcUrl" class="form-input" value="${escapeHtml(data.rpc_url||'')}" placeholder="">
            </div>
        </form>
    `;
    el.modalConfirmBtn.textContent = '保存';
    el.modalConfirmBtn.onclick = async () => {
        const newType = document.getElementById('dlType').value;
        const values = {};
        const name = document.getElementById('dlName').value.trim();
        const host = document.getElementById('dlHost').value.trim();
        const port = document.getElementById('dlPort').value.trim();
        const user = document.getElementById('dlUser').value.trim();
        const pass = document.getElementById('dlPass').value.trim();
        const rpc = document.getElementById('dlRpcUrl').value.trim();
        if (name) values.name = name;
        if (host) values.host = host;
        if (port) values.port = port;
        if (user) values.username = user;
        if (pass) values.password = pass;
        if (rpc) { values.rpc_url = rpc; }
        else if (host && port) { values.rpc_url = `http://${host}:${port}${RPC_PATHS[newType] || ''}`; }
        try {
            const newSection = 'downloader.' + newType;
            await saveConfigToApi(newSection, values);
            // 仅在「改类型」且原配置节确实存在时才删除旧节（添加流程 section 为空，
            // 删除空 section 会打出 /config/section/ 并触发 405 Method Not Allowed）
            if (section && section !== newSection) {
                try {
                    await deleteConfigSectionApi(section);
                } catch (e) {
                    showToast(`配置已保存，但删除旧配置节「${section}」失败: ${e.message}`, 'error');
                    hideModal();
                    await loadDownloaderConfigs();
                    return;
                }
            }
            showToast('下载器配置已保存', 'success');
            hideModal();
            await loadDownloaderConfigs();
        } catch (e) { showToast(`保存失败: ${e.message}`, 'error'); }
    };
    showModal();
}
window.editDownloaderConfig = editDownloaderConfig;

function showAddDownloaderModal() {
    editDownloaderConfig({ section: '', type: 'aria2' });
    el.modalTitle.textContent = '添加下载器';
    el.modalConfirmBtn.textContent = '添加';
}
window.showAddDownloaderModal = showAddDownloaderModal;

async function deleteDownloaderConfig(section) {
    if (!confirm(`确定删除下载器配置「${section}」？`)) return;
    try {
        await deleteConfigSectionApi(section);
        showToast('下载器配置已删除', 'success');
        await loadDownloaderConfigs();
    } catch (e) { showToast(`删除失败: ${e.message}`, 'error'); }
}
window.deleteDownloaderConfig = deleteDownloaderConfig;

// ===== 仪表盘 WebSocket（带指数退避重连）=====

const dashboardState = { ws: null, reconnectTimer: null, reconnectAttempt: 0, isConnected: false };

function connectDashboardWebSocket() {
    if (dashboardState.ws) return;
    try {
        dashboardState.ws = new WebSocket(`${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}/api/tasks/ws/dashboard`);
        dashboardState.ws.onopen = () => {
            const token = getAuthToken();
            if (token) dashboardState.ws.send(JSON.stringify({ type: 'auth', token }));
            dashboardState.isConnected = true;
            dashboardState.reconnectAttempt = 0;
        };
        dashboardState.ws.onmessage = (event) => {
            try {
                const data = JSON.parse(event.data);
                if (data.type === 'snapshot' || data.type === 'update') {
                    handleDashboardUpdate(data);
                }
            } catch (e) { console.error('[Dashboard] 解析消息失败:', e); }
        };
        dashboardState.ws.onclose = () => {
            dashboardState.isConnected = false;
            dashboardState.ws = null;
            dashboardScheduleReconnect();
        };
        dashboardState.ws.onerror = () => {};
    } catch (e) { console.error('[Dashboard] 连接失败:', e); dashboardScheduleReconnect(); }
}

function dashboardScheduleReconnect() {
    if (dashboardState.reconnectTimer) return;
    const delay = Math.min(1000 * Math.pow(2, dashboardState.reconnectAttempt), 30000);
    dashboardState.reconnectAttempt++;
    dashboardState.reconnectTimer = setTimeout(() => {
        dashboardState.reconnectTimer = null;
        connectDashboardWebSocket();
    }, delay);
}

function disconnectDashboardWebSocket() {
    if (dashboardState.ws) { dashboardState.ws.close(); dashboardState.ws = null; }
    if (dashboardState.reconnectTimer) { clearTimeout(dashboardState.reconnectTimer); dashboardState.reconnectTimer = null; }
}

function handleDashboardUpdate(data) {
    // 更新状态卡片
    if (data.stats) {
        const s = data.stats;
        if (el.statusDot) {
            el.statusDot.className = `status-dot ${state.status && state.status.is_running ? 'running' : 'stopped'}`;
        }
        if (el.statQueue) el.statQueue.textContent = s.queue || 0;
        if (el.statProcessing) el.statProcessing.textContent = s.processing || 0;
        if (el.statCompleted) el.statCompleted.textContent = s.completed || 0;
        if (el.statFailed) el.statFailed.textContent = s.failed || 0;
        if (el.queueCount) el.queueCount.textContent = s.queue || 0;
        if (state.status) {
            state.status.queue_size = s.queue || 0;
            state.status.processing_count = s.processing || 0;
            state.status.completed_count = s.completed || 0;
            state.status.failed_count = s.failed || 0;
        }
    }
    // 更新最近活动
    if (data.recent) {
        const items = data.recent.items || [];
        state.recentTotal = data.recent.total || 0;
        if (items.length === 0) {
            el.recentActivity.innerHTML = `<div class="empty-state"><p>暂无数据</p></div>`;
        } else {
            el.recentActivity.innerHTML = items.map((t, i) => `<div class="activity-item" style="animation-delay:${i * 30}ms">
                <div class="activity-dot ${t.status === 'completed' ? 'activity-dot-success' : 'activity-dot-danger'}"></div>
                <div class="activity-path" title="${escapeHtml(t.path)}">${escapeHtml(t.path)}</div>
                <div class="activity-status ${t.status === 'completed' ? 'activity-status-success' : 'activity-status-danger'}">${t.status === 'completed' ? '已完成' : '失败'}</div>
                <div class="activity-time">${formatRelativeTime(t.time)}</div>
            </div>`).join('');
        }
        // 重置分页到第一页
        state.recentPage = 1;
        if (el.recentTotal) el.recentTotal.textContent = data.recent.total || 0;
        if (el.recentPage) el.recentPage.textContent = 1;
        const recentPs = state.recentPageSize || 20;
        if (el.recentTotalPages) {
            const totalPages = Math.ceil((data.recent.total || 0) / recentPs) || 1;
            el.recentTotalPages.textContent = totalPages;
        }
        if (el.recentPrevBtn) el.recentPrevBtn.disabled = true;
        if (el.recentNextBtn) {
            const totalPages = Math.ceil((data.recent.total || 0) / recentPs) || 1;
            el.recentNextBtn.disabled = 1 >= totalPages;
        }
        if (el.recentPagination) el.recentPagination.style.display = (data.recent.total || 0) > 0 ? 'flex' : 'none';
    }
}

// ===== 上传进度 WebSocket（带指数退避重连）=====

const uploadState = { progresses: {}, ws: null, reconnectTimer: null, reconnectAttempt: 0, isConnected: false };
const WS_BASE_DELAY = 1000;
const WS_MAX_DELAY = 30000;

function connectUploadProgressWebSocket() {
    if (uploadState.ws) return;
    try {
        uploadState.ws = new WebSocket(`${location.protocol === 'https:' ? 'wss:' : 'ws:'}//${location.host}/api/tasks/ws/progress`);
        uploadState.ws.onopen = () => {
            const token = getAuthToken();
            if (token) uploadState.ws.send(JSON.stringify({ type: 'auth', token }));
            uploadState.isConnected = true;
            uploadState.reconnectAttempt = 0;
            updateUploadStatusDot(true);
            loadUploadProgress();
        };
        uploadState.ws.onmessage = (event) => {
            try {
                const data = JSON.parse(event.data);
                if (data.type === 'progress') handleUploadProgressUpdate(data);
            } catch (e) { console.error('[Upload] 解析消息失败:', e); }
        };
        uploadState.ws.onclose = () => {
            uploadState.isConnected = false;
            updateUploadStatusDot(false);
            uploadState.ws = null;
            scheduleReconnect();
        };
        uploadState.ws.onerror = () => {};
    } catch (e) { console.error('[Upload] 连接失败:', e); scheduleReconnect(); }
}

function scheduleReconnect() {
    if (uploadState.reconnectTimer) return;
    const delay = Math.min(WS_BASE_DELAY * Math.pow(2, uploadState.reconnectAttempt), WS_MAX_DELAY);
    uploadState.reconnectAttempt++;
    uploadState.reconnectTimer = setTimeout(() => {
        uploadState.reconnectTimer = null;
        connectUploadProgressWebSocket();
    }, delay);
}

function disconnectUploadProgressWebSocket() {
    if (uploadState.ws) { uploadState.ws.close(); uploadState.ws = null; }
    if (uploadState.reconnectTimer) { clearTimeout(uploadState.reconnectTimer); uploadState.reconnectTimer = null; }
}

async function loadUploadProgress() {
    try {
        const result = await loadUploadProgressFromApi();
        if (result && result.progresses) {
            uploadState.progresses = result.progresses;
            updateUploadProgressList();
        }
    } catch (e) { console.error('[Upload] 加载进度失败:', e); }
}

function handleUploadProgressUpdate(data) {
    const { file_path, filename, uploader, progress, uploaded_bytes, total_bytes, speed, status, error } = data;
    uploadState.progresses[file_path] = { filename, uploader, progress, uploaded_bytes, total_bytes, speed, status, error, timestamp: Date.now() };
    if (status === 'completed' || status === 'failed') {
        setTimeout(() => { delete uploadState.progresses[file_path]; updateUploadProgressList(); }, 5000);
    }
    updateUploadProgressList();
}

function updateUploadStatusDot(isActive) {
    if (el.uploadStatusDot) {
        el.uploadStatusDot.className = isActive ? 'upload-status-dot active' : 'upload-status-dot';
    }
}

function updateUploadProgressList() {
    if (!el.uploadProgressList) return;
    const progresses = Object.values(uploadState.progresses);
    const activeUploads = progresses.filter(p => p.status === 'uploading');
    updateUploadStatusDot(activeUploads.length > 0);

    if (progresses.length === 0) {
        el.uploadProgressList.innerHTML = `<tr><td colspan="5"><div class="empty-state"><p>暂无上传任务</p></div></td></tr>`;
        return;
    }

    el.uploadProgressList.innerHTML = progresses.map(p => {
        const statusBadge = p.status === 'uploading' ? '<span class="badge badge-warning">上传中</span>'
            : p.status === 'completed' ? '<span class="badge badge-success">已完成</span>'
            : p.status === 'failed' ? '<span class="badge badge-danger">失败</span>' : '';
        const uploaderNames = { 'cloud189': '天翼云盘', 'yun139': '139云盘', 'p123': '123云盘', 'emos': 'Emos' };
        const pct = Math.min(100, Math.max(0, p.progress || 0));
        return `<tr>
            <td style="font-family:monospace;font-size:0.8125rem">${escapeHtml(p.filename || '未知文件')}</td>
            <td><span class="uploader-badge uploader-${p.uploader}">${escapeHtml(uploaderNames[p.uploader] || p.uploader)}</span></td>
            <td style="min-width:150px">
                <div class="progress-bar-container"><div class="progress-bar-fill" style="width:${pct}%"></div></div>
                <div class="progress-text">${formatSize(p.uploaded_bytes || 0)} / ${formatSize(p.total_bytes || 0)}</div>
                <small style="color:var(--text-muted)">${pct.toFixed(1)}%</small>
            </td>
            <td>${escapeHtml(p.speed || '-')}</td>
            <td>${statusBadge}${p.error ? `<br><small style="color:var(--accent-danger)">${escapeHtml(p.error)}</small>` : ''}</td>
        </tr>`;
    }).join('');
}

// ===== 用户管理 =====

let _users = [];

async function loadUsers() {
    try {
        _users = await loadUsersFromApi();
        renderUsers();
    } catch (e) { if (!e.message.includes('登录已过期')) console.error('加载用户失败:', e); }
}

function renderUsers() {
    if (!_users.length) {
        el.userList.innerHTML = `<tr><td colspan="6"><div class="empty-state"><p>暂无用户</p></div></td></tr>`;
        return;
    }
    el.userList.innerHTML = _users.map(u => `<tr>
        <td>${u.id}</td>
        <td><strong>${escapeHtml(u.username)}</strong></td>
        <td><span class="badge ${u.role === 'admin' ? 'badge-success' : 'badge-info'}">${escapeHtml(u.role)}</span></td>
        <td><span class="badge ${u.enabled ? 'badge-success' : 'badge-danger'}">${u.enabled ? '启用' : '禁用'}</span></td>
        <td style="font-size:0.8125rem;color:var(--text-muted)">${u.created_at ? new Date(u.created_at).toLocaleString() : '-'}</td>
        <td><div class="btn-cell">
            <button class="save-btn" onclick="editUser('${u.id}')">编辑</button>
            <button class="del-btn" onclick="deleteUser('${u.id}')">删除</button>
        </div></td>
    </tr>`).join('');
}

function showAddUserModal() {
    el.modalTitle.textContent = '添加用户';
    el.modalBody.innerHTML = `
        <form id="userForm" onsubmit="return false">
            <div class="form-group">
                <label class="form-label">用户名</label>
                <input type="text" id="ufUsername" class="form-input" placeholder="请输入用户名" autocomplete="off">
            </div>
            <div class="form-group">
                <label class="form-label">密码</label>
                <input type="password" id="ufPassword" class="form-input" placeholder="请输入密码" autocomplete="new-password">
            </div>
            <div class="form-group">
                <label class="form-label">角色</label>
                <select id="ufRole" class="form-input">
                    <option value="user">普通用户</option>
                    <option value="admin">管理员</option>
                </select>
            </div>
            <div class="form-group">
                <label class="form-label"><input type="checkbox" id="ufEnabled" checked> 启用</label>
            </div>
        </form>
    `;
    el.modalConfirmBtn.textContent = '添加';
    el.modalConfirmBtn.onclick = async () => {
        const username = document.getElementById('ufUsername').value.trim();
        const password = document.getElementById('ufPassword').value.trim();
        const role = document.getElementById('ufRole').value;
        const enabled = document.getElementById('ufEnabled').checked;
        if (!username) { showToast('请输入用户名', 'error'); return; }
        if (!password) { showToast('请输入密码', 'error'); return; }
        try {
            await createUserViaApi({ username, password, role, enabled });
            showToast('用户已创建', 'success');
            hideModal();
            await loadUsers();
        } catch (e) { showToast('创建失败: ' + e.message, 'error'); }
    };
    showModal();
}
window.showAddUserModal = showAddUserModal;

async function editUser(userId) {
    const u = _users.find(x => x.id == userId);
    if (!u) return;
    el.modalTitle.textContent = '编辑用户 — ' + u.username;
    el.modalBody.innerHTML = `
        <form id="userForm" onsubmit="return false">
            <div class="form-group">
                <label class="form-label">用户名</label>
                <input type="text" id="ufUsername" class="form-input" value="${escapeHtml(u.username)}" autocomplete="off">
            </div>
            <div class="form-group">
                <label class="form-label">密码（留空不修改）</label>
                <input type="password" id="ufPassword" class="form-input" placeholder="留空则保持原密码" autocomplete="new-password">
            </div>
            <div class="form-group">
                <label class="form-label">角色</label>
                <select id="ufRole" class="form-input">
                    <option value="user" ${u.role === 'user' ? 'selected' : ''}>普通用户</option>
                    <option value="admin" ${u.role === 'admin' ? 'selected' : ''}>管理员</option>
                </select>
            </div>
            <div class="form-group">
                <label class="form-label"><input type="checkbox" id="ufEnabled" ${u.enabled ? 'checked' : ''}> 启用</label>
            </div>
        </form>
    `;
    el.modalConfirmBtn.textContent = '保存';
    el.modalConfirmBtn.onclick = async () => {
        const data = {};
        const username = document.getElementById('ufUsername').value.trim();
        const password = document.getElementById('ufPassword').value.trim();
        const role = document.getElementById('ufRole').value;
        const enabled = document.getElementById('ufEnabled').checked;
        if (!username) { showToast('请输入用户名', 'error'); return; }
        data.username = username;
        if (password) data.password = password;
        data.role = role;
        data.enabled = enabled;
        try {
            await updateUserViaApi(userId, data);
            showToast('用户已更新', 'success');
            hideModal();
            await loadUsers();
        } catch (e) { showToast('更新失败: ' + e.message, 'error'); }
    };
    showModal();
}
window.editUser = editUser;

async function deleteUser(userId) {
    const u = _users.find(x => x.id == userId);
    if (!confirm('确定删除用户「' + (u ? u.username : userId) + '」？')) return;
    try {
        await deleteUserViaApi(userId);
        showToast('用户已删除', 'success');
        await loadUsers();
    } catch (e) { showToast('删除失败: ' + e.message, 'error'); }
}
window.deleteUser = deleteUser;

// ===== API Key 管理 =====

let _apiKeys = [];

async function loadApiKeys() {
    try {
        _apiKeys = await loadApiKeysFromApi();
        renderApiKeys();
    } catch (e) { if (!e.message.includes('登录已过期')) console.error('加载 API Key 失败:', e); }
}

function renderApiKeys() {
    if (!_apiKeys.length) {
        el.apiKeyList.innerHTML = `<tr><td colspan="6"><div class="empty-state"><p>暂无 API Key</p></div></td></tr>`;
        return;
    }
    el.apiKeyList.innerHTML = _apiKeys.map(k => `<tr>
        <td>${k.id}</td>
        <td><strong>${escapeHtml(k.name || '(未命名)')}</strong></td>
        <td><span class="badge ${k.enabled ? 'badge-success' : 'badge-danger'}">${k.enabled ? '启用' : '禁用'}</span></td>
        <td style="font-size:0.8125rem;color:var(--text-muted)">${k.last_used_at ? new Date(k.last_used_at).toLocaleString() : '从未使用'}</td>
        <td style="font-size:0.8125rem;color:var(--text-muted)">${k.created_at ? new Date(k.created_at).toLocaleString() : '-'}</td>
        <td><div class="btn-cell">
            <button class="save-btn" onclick="toggleApiKey(${k.id})">${k.enabled ? '禁用' : '启用'}</button>
            <button class="del-btn" onclick="deleteApiKey(${k.id})">删除</button>
        </div></td>
    </tr>`).join('');
}

function showAddApiKeyModal() {
    el.modalTitle.textContent = '添加 API Key';
    el.modalBody.innerHTML = `
        <form id="apiKeyForm" onsubmit="return false">
            <div class="form-group">
                <label class="form-label">名称</label>
                <input type="text" id="akName" class="form-input" placeholder="用于备注，如：emya 入库、脚本调用">
            </div>
            <div class="form-group" style="color:var(--text-muted);font-size:0.8125rem">
                创建后将只展示一次明文 Key，请立即复制保存。
            </div>
        </form>
    `;
    el.modalConfirmBtn.textContent = '创建';
    el.modalConfirmBtn.onclick = async () => {
        const name = document.getElementById('akName').value.trim();
        try {
            const result = await createApiKeyViaApi({ name });
            hideModal();
            showCreatedApiKeyModal(result.api_key);
            await loadApiKeys();
        } catch (e) { showToast('创建失败: ' + e.message, 'error'); }
    };
    showModal();
}
window.showAddApiKeyModal = showAddApiKeyModal;

function showCreatedApiKeyModal(apiKey) {
    el.modalTitle.textContent = 'API Key 已创建';
    el.modalBody.innerHTML = `
        <div class="form-group">
            <label class="form-label">请立即复制保存（仅展示一次）</label>
            <div style="display:flex;gap:8px;align-items:center">
                <input type="text" id="newAkValue" class="form-input" value="${escapeHtml(apiKey)}" readonly style="font-family:var(--font-mono)" onclick="this.select()">
                <button class="btn btn-primary btn-sm" id="copyAkBtn">复制</button>
            </div>
        </div>
    `;
    document.getElementById('copyAkBtn').addEventListener('click', async () => {
        try {
            await navigator.clipboard.writeText(apiKey);
            showToast('已复制到剪贴板', 'success');
        } catch (e) {
            const input = document.getElementById('newAkValue');
            input.select();
            document.execCommand('copy');
            showToast('已复制', 'success');
        }
    });
    el.modalFooter.style.display = 'flex';
    el.modalConfirmBtn.textContent = '关闭';
    el.modalConfirmBtn.onclick = hideModal;
    showModal();
}

async function toggleApiKey(keyId) {
    const k = _apiKeys.find(x => x.id == keyId);
    if (!k) return;
    try {
        await updateApiKeyViaApi(keyId, { enabled: !k.enabled });
        showToast(k.enabled ? '已禁用' : '已启用', 'success');
        await loadApiKeys();
    } catch (e) { showToast('操作失败: ' + e.message, 'error'); }
}
window.toggleApiKey = toggleApiKey;

async function deleteApiKey(keyId) {
    if (!confirm('确定删除此 API Key？删除后立即失效。')) return;
    try {
        await deleteApiKeyViaApi(keyId);
        showToast('API Key 已删除', 'success');
        await loadApiKeys();
    } catch (e) { showToast('删除失败: ' + e.message, 'error'); }
}
window.deleteApiKey = deleteApiKey;

// ===== 网盘整理 =====

const ORGANIZE_PROVIDER_TITLES = { p123: '123云盘整理', yun139: '139云盘整理' };

function switchOrganizeProvider(provider) {
    if (state.organizeProvider === provider) {
        loadOrganizeStatus();
        return;
    }
    state.organizeIdsByProvider[state.organizeProvider] = {
        sourceId: el.organizeSourceInput.value.trim(),
        targetId: el.organizeTargetInput.value.trim()
    };
    state.organizeProvider = provider;
    el.organizeProviderTabs.forEach(tab => tab.classList.toggle('active', tab.dataset.provider === provider));
    el.organizeTitle.textContent = ORGANIZE_PROVIDER_TITLES[provider] || provider;
    const saved = state.organizeIdsByProvider[provider] || { sourceId: '', targetId: '' };
    el.organizeSourceInput.value = saved.sourceId;
    el.organizeTargetInput.value = saved.targetId;
    el.organizeSourceInput.placeholder = '默认使用配置中的 organize_source_id';
    el.organizeTargetInput.placeholder = '默认使用配置中的 organize_target_id';
    el.organizeAvailableBadge.textContent = '未配置';
    el.organizeAvailableBadge.className = 'badge';
    loadOrganizeStatus();
    stopOrganizePolling();
}

function organizeProviderName() {
    return state.organizeProvider === 'yun139' ? '139云盘' : '123云盘';
}

function getOrganizeIds() {
    const sourceId = el.organizeSourceInput.value.trim();
    const targetId = el.organizeTargetInput.value.trim();
    return { sourceId: sourceId || null, targetId: targetId || null };
}

async function loadOrganizeStatus() {
    try {
        const s = await loadOrganizeStatusFromApi(state.organizeProvider);
        el.organizeAvailableBadge.textContent = s.available ? '可用' : '未配置';
        el.organizeAvailableBadge.className = s.available ? 'badge badge-success' : 'badge badge-warning';
        el.organizeSourceInput.placeholder = s.organize_source_id ? `默认: ${s.organize_source_id}` : '默认使用配置中的 organize_source_id';
        el.organizeTargetInput.placeholder = s.organize_target_id ? `默认: ${s.organize_target_id}` : '默认使用配置中的 organize_target_id';
        const running = !!s.running;
        el.organizeStartBtn.disabled = running;
        el.organizePreviewBtn.disabled = running;
        el.organizeCountBtn.disabled = running;
        el.organizeCancelBtn.disabled = !running;
        if (running) {
            setOrganizeStatusBadge('运行中', 'badge-info');
            startOrganizePolling();
        }
    } catch (e) { showToast('获取整理状态失败: ' + e.message, 'error'); }
}

function setOrganizeStatusBadge(text, cls) {
    el.organizeStatusBadge.textContent = text;
    el.organizeStatusBadge.className = 'badge ' + (cls || '');
}

async function countOrganizeFiles() {
    const { sourceId } = getOrganizeIds();
    try {
        el.organizeCountBtn.disabled = true;
        setButtonLoading(el.organizeCountBtn, true);
        const r = await loadOrganizeCountFromApi(state.organizeProvider, sourceId);
        setButtonLoading(el.organizeCountBtn, false);
        el.organizeCountBtn.disabled = false;
        showToast(`${organizeProviderName()} 共发现 ${r.count} 个视频文件`, 'success');
    } catch (e) {
        setButtonLoading(el.organizeCountBtn, false);
        el.organizeCountBtn.disabled = false;
        showToast('统计失败: ' + e.message, 'error');
    }
}

async function runOrganize(dryRun) {
    const { sourceId, targetId } = getOrganizeIds();
    if (!sourceId && !targetId) {
        showConfirm(
            '确认整理',
            `未指定源目录/目标目录，将使用配置中的 organize_source_id / organize_target_id 执行${dryRun ? '试运行' : '整理'}，是否继续？`,
            () => doRunOrganize(dryRun, sourceId, targetId),
            '继续'
        );
        return;
    }
    await doRunOrganize(dryRun, sourceId, targetId);
}

async function doRunOrganize(dryRun, sourceId, targetId) {
    try {
        el.organizeStartBtn.disabled = true;
        el.organizePreviewBtn.disabled = true;
        el.organizeCountBtn.disabled = true;
        el.organizeCancelBtn.disabled = false;
        setOrganizeStatusBadge('运行中', 'badge-info');
        el.organizeErrors.textContent = '';
        el.organizeResultSuccess.textContent = '0';
        el.organizeResultFailed.textContent = '0';
        el.organizeResultSkipped.textContent = '0';
        el.organizeResultTotal.textContent = '0';
        const r = await runOrganizeViaApi(state.organizeProvider, dryRun, sourceId, targetId);
        showToast(`${dryRun ? '试运行' : '整理'}已开始`, 'success');
        startOrganizePolling();
    } catch (e) {
        el.organizeStartBtn.disabled = false;
        el.organizePreviewBtn.disabled = false;
        el.organizeCountBtn.disabled = false;
        el.organizeCancelBtn.disabled = true;
        setOrganizeStatusBadge('空闲', '');
        showToast('启动失败: ' + e.message, 'error');
    }
}

async function cancelOrganize() {
    try {
        await cancelOrganizeViaApi(state.organizeProvider);
        showToast('已发送取消请求', 'info');
    } catch (e) { showToast('取消失败: ' + e.message, 'error'); }
}

function startOrganizePolling() {
    stopOrganizePolling();
    state.organizePollTimer = setInterval(pollOrganizeProgress, 1000);
    pollOrganizeProgress();
}

function stopOrganizePolling() {
    if (state.organizePollTimer) {
        clearInterval(state.organizePollTimer);
        state.organizePollTimer = null;
    }
}

async function pollOrganizeProgress() {
    let p;
    try {
        p = await loadOrganizeProgressFromApi(state.organizeProvider);
    } catch (e) {
        stopOrganizePolling();
        setOrganizeStatusBadge('错误', 'badge-danger');
        return;
    }
    const total = p.total || 0;
    const processed = p.processed || 0;
    el.organizeCountText.textContent = `${processed} / ${total}`;
    const pct = total > 0 ? Math.min(100, Math.round(processed / total * 100)) : (processed > 0 ? 100 : 0);
    el.organizeProgressBar.style.width = pct + '%';

    const currentName = p.current_name || '';
    switch (p.action) {
        case 'recognized': el.organizeProgressText.textContent = `识别中: ${currentName}`; break;
        case 'skipped': el.organizeProgressText.textContent = `跳过: ${currentName}`; break;
        case 'preview': el.organizeProgressText.textContent = `预览: ${currentName} ${p.detail || ''}`; break;
        case 'organized': el.organizeProgressText.textContent = `已整理: ${currentName} ${p.detail || ''}`; break;
        case 'failed': el.organizeProgressText.textContent = `失败: ${currentName}`; break;
        case 'completed': el.organizeProgressText.textContent = '整理完成'; break;
        case 'cancelled': el.organizeProgressText.textContent = '已取消'; break;
        default: el.organizeProgressText.textContent = currentName || '等待开始...';
    }

    // 实时成败统计（后端每处理一个文件即更新）
    if (typeof p.success === 'number') {
        el.organizeResultSuccess.textContent = p.success;
        el.organizeResultFailed.textContent = p.failed;
        el.organizeResultSkipped.textContent = p.skipped;
        el.organizeResultTotal.textContent = processed;
    } else if (p.result) {
        el.organizeResultSuccess.textContent = p.result.success || 0;
        el.organizeResultFailed.textContent = p.result.failed || 0;
        el.organizeResultSkipped.textContent = p.result.skipped || 0;
        el.organizeResultTotal.textContent = p.result.total || 0;
    }

    if (p.result && (p.result.errors || []).length > 0) {
        el.organizeErrors.innerHTML = '<strong>错误:</strong><br>' + p.result.errors.slice(0, 20).map(e => escapeHtml(String(e))).join('<br>');
    }

    if (p.status === 'done') {
        stopOrganizePolling();
        setOrganizeStatusBadge(p.action === 'failed' ? '失败' : '完成', p.action === 'failed' ? 'badge-danger' : 'badge-success');
        el.organizeStartBtn.disabled = false;
        el.organizePreviewBtn.disabled = false;
        el.organizeCountBtn.disabled = false;
        el.organizeCancelBtn.disabled = true;
        if (p.action === 'failed') showToast('整理过程中出现错误', 'error');
        else showToast('整理完成', 'success');
    } else {
        setOrganizeStatusBadge('运行中', 'badge-info');
        el.organizeCancelBtn.disabled = false;
    }
}


// ===== 回收站清理 =====
const RECYCLE_PROVIDER_LABELS = { p123: '123云盘', yun139: '139云盘', cloud189: '天翼云盘' };

async function loadRecycleStatus() {
    if (!el.recycleTableBody) return;
    try {
        const data = await loadRecycleStatusFromApi();
        renderRecycleStatus(data);
        (data.providers || []).forEach(p => refreshRecycleStats(p.name));
    } catch (e) {
        el.recycleTableBody.innerHTML = '<tr><td colspan="4" style="color:var(--red)">加载失败: ' + escapeHtml(e.message) + '</td></tr>';
    }
}

function renderRecycleStatus(data) {
    const c = data.cleaner || {};
    const enabled = !!c.enabled;
    if (el.recycleEnabledBadge) {
        el.recycleEnabledBadge.textContent = enabled ? (c.thread_alive ? '定时运行中' : '定时已启用') : '定时未启用';
        el.recycleEnabledBadge.className = 'badge ' + (enabled ? 'badge-success' : 'badge-warning');
    }
    if (el.recycleScheduleText) {
        const slots = (c.daily_at || []).join('、') || '-';
        const targets = (c.providers || []).map(n => RECYCLE_PROVIDER_LABELS[n] || n).join('、') || '-';
        let text = `定时策略：每日 ${slots} 清空 ${targets} 回收站（清空后不可恢复）`;
        if (enabled && c.next_run_at) text += ` · 下次执行 ${c.next_run_at.replace('T', ' ')}`;
        text += ' · 修改请到「配置管理 → 回收站清理」';
        el.recycleScheduleText.textContent = text;
    }
    if (el.recycleLastResult) {
        const results = c.last_results || [];
        el.recycleLastResult.textContent = c.last_run_at
            ? `上次执行 ${c.last_run_at.replace('T', ' ')}：` + results.map(r => `${RECYCLE_PROVIDER_LABELS[r.provider] || r.provider} ${r.message || '无变更'}`).join('；')
            : '本进程尚未执行过清理';
    }
    const providers = data.providers || [];
    if (!providers.length) {
        el.recycleTableBody.innerHTML = '<tr><td colspan="4" style="color:var(--text-muted)">暂无可用的回收站 Provider</td></tr>';
        return;
    }
    el.recycleTableBody.innerHTML = providers.map(p => {
        const label = RECYCLE_PROVIDER_LABELS[p.name] || p.label || p.name;
        const disabled = p.available ? '' : ' disabled';
        return `<tr>
            <td>${escapeHtml(label)}</td>
            <td id="recycle-count-${escapeHtml(p.name)}" style="color:var(--text-muted)">—</td>
            <td id="recycle-size-${escapeHtml(p.name)}" style="color:var(--text-muted)">—</td>
            <td>
                <div style="display:flex;gap:8px;flex-wrap:wrap">
                    <button class="btn btn-secondary btn-sm" data-action="stats" data-provider="${escapeHtml(p.name)}">查询</button>
                    <button class="btn btn-secondary btn-sm" data-action="dry" data-provider="${escapeHtml(p.name)}"${disabled}>试运行</button>
                    <button class="btn btn-danger btn-sm" data-action="clear" data-provider="${escapeHtml(p.name)}"${disabled}>清空回收站</button>
                </div>
            </td>
        </tr>`;
    }).join('');
}

async function refreshRecycleStats(provider) {
    const countCell = document.getElementById('recycle-count-' + provider);
    const sizeCell = document.getElementById('recycle-size-' + provider);
    if (!countCell || !sizeCell) return;
    countCell.textContent = '查询中...';
    countCell.style.color = 'var(--text-muted)';
    sizeCell.textContent = '—';
    try {
        const r = await loadRecycleStatsFromApi(provider);
        const s = r.stats || {};
        if (!s.available) {
            countCell.textContent = '未配置';
            sizeCell.textContent = s.error || '—';
            return;
        }
        if (s.error) {
            countCell.textContent = '查询失败';
            countCell.style.color = 'var(--red)';
            sizeCell.textContent = s.error;
            return;
        }
        countCell.textContent = `${s.count}${s.truncated ? '+' : ''} 项`;
        countCell.style.color = s.count > 0 ? 'var(--text)' : 'var(--text-muted)';
        sizeCell.textContent = formatSize(s.size || 0);
    } catch (e) {
        countCell.textContent = '查询失败';
        countCell.style.color = 'var(--red)';
        sizeCell.textContent = e.message;
    }
}

function setRecycleButtonsBusy(provider, busy) {
    document.querySelectorAll(`#recycleTableBody button[data-provider="${provider}"]`).forEach(b => {
        b.disabled = busy;
    });
}

function confirmRecycleClean(provider) {
    const label = RECYCLE_PROVIDER_LABELS[provider] || provider;
    showConfirm(
        '确认清空回收站',
        `${label} 回收站将被彻底删除且不可恢复，是否继续？`,
        () => runRecycleClean(provider, false),
        '确认清空'
    );
}

async function runRecycleClean(provider, dryRun) {
    if (state.recycleBusy[provider]) {
        showToast('该网盘回收站清理正在进行中', 'info');
        return;
    }
    const label = RECYCLE_PROVIDER_LABELS[provider] || provider;
    state.recycleBusy[provider] = true;
    setRecycleButtonsBusy(provider, true);
    try {
        const r = await runRecycleCleanViaApi(provider, dryRun);
        const res = r.result || {};
        const ok = !!r.success;
        const prefix = dryRun ? '试运行' : '清空';
        if (!ok && res.skipped) showToast(`${label} ${prefix}未执行: ${res.message || ''}`, 'error');
        else showToast(`${label} ${prefix}：${res.message || '完成'}`, ok ? 'success' : 'error');
        if (el.recycleLastResult) {
            el.recycleLastResult.textContent = `上次执行 ${res.finished_at ? res.finished_at.replace('T', ' ') : ''}：${label} ${res.message || ''}`;
        }
        refreshRecycleStats(provider);
    } catch (e) {
        showToast(`${label} 清理失败: ` + e.message, 'error');
    } finally {
        state.recycleBusy[provider] = false;
        setRecycleButtonsBusy(provider, false);
    }
}

// ===== RSS 订阅池页面逻辑 =====

function switchRssSubTab(tabName) {
    state.rssSubTab = tabName;
    el.rssSubTabs.forEach(t => t.classList.toggle('active', t.dataset.tab === tabName));
    if (el.rssPoolCard) el.rssPoolCard.style.display = tabName === 'pool' ? '' : 'none';
    if (el.rssCandidatesCard) el.rssCandidatesCard.style.display = tabName === 'candidates' ? '' : 'none';
    if (tabName === 'pool') loadRssPool();
    else loadRssCandidates();
}

async function loadRssPickerAll() {
    await loadRssPickerStatus();
    if (state.rssSubTab === 'pool') await loadRssPool();
    else await loadRssCandidates();
}

async function loadRssPickerStatus() {
    try {
        const res = await loadRssPickerStatusFromApi();
        const s = res.status || {};
        state.rssStatus = s;
        if (el.rssStatusBadge) {
            el.rssStatusBadge.textContent = s.enabled ? (s.running ? '运行中...' : `自动调度 · 每 ${s.poll_interval_min} 分钟`) : '已停用';
            el.rssStatusBadge.className = 'badge ' + (s.enabled ? 'badge-success' : 'badge-warning');
        }
        const capVal = s.pool_cap_gb ?? 70;
        if (el.rssStatPool) el.rssStatPool.textContent = `${s.pool_used_gb ?? 0} / ${capVal}G`;
        if (el.rssSubtitleLine) el.rssSubtitleLine.textContent = `先下载后对比（${capVal}G 做种缓冲池 · 国产剧洗码直传 · 外剧/动漫延迟等 139 秒传）`;
        if (el.rssMeterTitle) el.rssMeterTitle.textContent = `本地 ${capVal}G 缓冲池容量水位`;
        if (el.rssPoolTab) el.rssPoolTab.textContent = `${capVal}G 缓冲池实时监控`;
        if (el.rssStatComparing) el.rssStatComparing.textContent = String(s.qb_counts?.comparing ?? 0);
        if (el.rssStatRapid) el.rssStatRapid.textContent = String(s.qb_counts?.rapid_wait ?? 0);
        if (el.rssStatLocked) el.rssStatLocked.textContent = `${s.locked_groups_count ?? 0} 组 / ${s.today_admitted_gb ?? 0}G`;
        if (el.rssStatUpload) {
            const ug = s.today_real_upload_gb ?? 0;
            const uc = s.today_real_upload_count ?? 0;
            el.rssStatUpload.textContent = `${ug}G (${uc})`;
        }
        if (el.rssPoolProgressBar) {
            const pct = s.pool_cap_gb > 0 ? Math.min(100, Math.round((s.pool_used_gb / s.pool_cap_gb) * 100)) : 0;
            el.rssPoolProgressBar.style.width = `${pct}%`;
            el.rssPoolProgressBar.style.background = pct >= 90 ? 'var(--red)' : (pct >= 75 ? 'var(--yellow)' : 'var(--accent)');
        }
        if (el.rssStrategyLine) {
            el.rssStrategyLine.textContent = `实际已占 ${s.pool_used_gb ?? 0}G（队列总重 ${s.pool_reserved_gb ?? 0}G · 下载对比上限 ${s.comparing_pool_max_pct ?? 60}% · ${s.pool_high_watermark_pct ?? 85}% 预排空）· 仅免费(余≥${s.min_free_left_hours ?? 0.5}h) · 缺库优先 · 电影≤${s.max_torrent_size_gb ?? 15}G(WEB-DL≤${s.max_movie_webdl_gb ?? 20}G) / 剧集≤${s.max_tv_size_gb ?? 35}G(大包拆下≤${s.max_partial_pack_gb ?? 150}G) · 预对比 ${s.pre_compare_wait_hours ?? 0.5}h / 对比窗 ${s.compare_window_hours}h · 每 ${s.rapid_probe_interval_hours ?? 0.5}h 试秒传（至少蹲守 ${s.min_rapid_wait_hours ?? 3}h · 连败 ${s.rapid_pressure_max_probes ?? 8} 次 · 保底 ${s.foreign_delay_hours}h）· 磁盘剩余 ${s.disk_free_gb}G`;
        }
        if (el.rssLastRunLine) {
            const ls = s.last_summary || {};
            el.rssLastRunLine.textContent = s.last_run_at
                ? `最近轮询 ${s.last_run_at.replace('T', ' ').slice(0, 19)}：抓种 ${ls.polled ?? 0} / 新增 ${ls.new_candidates ?? 0} / 入池 ${ls.admitted ?? 0} / 选定冠军 ${ls.winners ?? 0} / 淘汰 ${ls.eliminated ?? 0} / 唤醒 ${ls.woken ?? 0}${ls.probed ? ' / 试秒传 ' + ls.probed + '(中' + (ls.probe_hits ?? 0) + ')' : ''}${ls.emya_skipped ? ' / Emya已有优版跳过 ' + ls.emya_skipped : ''}${ls.evicted ? ' / 水位提前释放 ' + ls.evicted : ''}${ls.seed_completed ? ' / 保种到期清理 ' + ls.seed_completed : ''}${ls.pending_expired ? ' / 过期裁剪 ' + ls.pending_expired : ''}`
                : `Cookie 状态：${s.has_cookie ? '已就绪' : '未配置（请点击右上角设置）'}`;
        }
        if (el.rssUploadHistoryLine) {
            const realGb = s.today_real_upload_gb ?? 0;
            const realCnt = s.today_real_upload_count ?? 0;
            const rapidGb = s.today_rapid_upload_gb ?? 0;
            const rapidCnt = s.today_rapid_upload_count ?? 0;
            const days = (s.recent_daily_uploads || [])
                .filter(d => d.real_upload_count > 0 || d.rapid_upload_count > 0)
                .map(d => `${d.date.slice(5)}: 实传${d.real_upload_gb}G(${d.real_upload_count})` + (d.rapid_upload_count > 0 ? `/秒传${d.rapid_upload_gb}G` : ''))
                .join(' ｜ ');
            el.rssUploadHistoryLine.textContent = `今日真实上传(不含秒传): ${realGb}G (${realCnt}个) · 今日秒传: ${rapidGb}G (${rapidCnt}个)` + (days ? ` · 近几日: ${days}` : '');
        }
    } catch (e) {
        if (el.rssStatusBadge) {
            el.rssStatusBadge.textContent = '加载失败';
            el.rssStatusBadge.className = 'badge badge-danger';
        }
    }
}

function formatMediaClassBadge(mclass) {
    if (mclass === 'domestic_tv') return '<span class="badge badge-info rss-nowrap">国产 · 洗码</span>';
    if (mclass === 'anime') return '<span class="badge badge-warning rss-nowrap">动漫 · 秒传</span>';
    return '<span class="badge badge-success rss-nowrap">外剧 · 秒传</span>';
}

function formatPoolStageBadge(item) {
    if (item.stage === 'comparing') return '<span class="badge badge-warning rss-nowrap">对比观察中</span>';
    if (item.stage === 'rapid_wait') {
        const probeHint = item.progress >= 100
            ? (item.probe_count > 0
                ? `<div class="rss-nowrap" style="font-size:0.72rem;color:var(--text-muted);margin-top:2px">已试 ${item.probe_count} 次 · ${item.next_probe_hours > 0 ? item.next_probe_hours + 'h后重测' : '待重测'}</div>`
                : '<div class="rss-nowrap" style="font-size:0.72rem;color:var(--text-muted);margin-top:2px">待首次试秒传</div>')
            : '';
        return `<span class="badge badge-info rss-nowrap">保底剩 ${item.wait_left_hours ?? '?'}h</span>${probeHint}`;
    }
    if (item.stage === 'ready') return '<span class="badge badge-success rss-nowrap">待上传入库</span>';
    if (item.stage === 'manual') return '<span class="badge badge-info rss-nowrap">手动 · 8086</span>';
    if (item.stage === 'seeding') return `<span class="badge badge-success rss-nowrap">已上传保种 · 剩 ${item.wait_left_hours ?? 0}h</span>`;
    return `<span class="badge rss-nowrap">${escapeHtml(item.state || '未知')}</span>`;
}

function formatQbStateCn(st) {
    const map = {
        'downloading': '下载中', 'queuedDL': '排队等待', 'stalledDL': '无速停滞',
        'metaDL': '解析种子', 'uploading': '做种中', 'stalledUP': '等待做种',
        'queuedUP': '排队做种', 'checkingDL': '校验中', 'pausedDL': '已暂停',
        'stoppedDL': '已停止', 'error': '错误'
    };
    return map[st] || st || '未知';
}

function renderRssPoolTable() {
    if (!el.rssPoolTableBody) return;
    let items = state.rssPoolItems || [];
    if (state.rssPoolStage) {
        if (state.rssPoolStage === 'downloading') items = items.filter(i => i.progress < 100 && i.state !== 'queuedDL');
        else if (state.rssPoolStage === 'queued') items = items.filter(i => i.state === 'queuedDL');
        else items = items.filter(i => i.stage === state.rssPoolStage);
    }
    if (state.rssPoolSearch) {
        const q = state.rssPoolSearch;
        items = items.filter(i => ((i.display_title || '') + ' ' + (i.title || i.name || '') + ' ' + (i.group_key || '')).toLowerCase().includes(q));
    }
    if (el.rssPoolCountText) el.rssPoolCountText.textContent = `共 ${items.length} 项`;
    if (!items.length) {
        el.rssPoolTableBody.innerHTML = '<tr><td colspan="7"><div class="empty-state"><p>暂无匹配的池内任务</p></div></td></tr>';
        return;
    }
    el.rssPoolTableBody.innerHTML = items.map(it => {
        const canSetWinner = it.stage === 'comparing' && it.torrent_id;
        const canWake = (it.progress >= 100 || it.stage === 'manual') && it.stage !== 'ready' && it.stage !== 'seeding';
        const barColor = it.progress >= 100 ? 'var(--green)' : (it.dlspeed_mb > 0.1 ? 'var(--accent)' : 'var(--yellow)');
        const dlColor = it.dlspeed_mb >= 0.1 ? 'var(--green)' : (it.state === 'downloading' || it.state === 'stalledDL' ? 'var(--yellow)' : 'var(--text-muted)');
        return `<tr>
            <td>
                <div class="rss-title" title="${escapeHtml(it.display_title || it.title || it.name)}">${it.is_sub ? '<span class="badge badge-info" style="margin-right:4px">订阅</span>' : ''}${it.is_manual ? '<span class="badge" style="margin-right:4px">8086手动</span>' : ''}${escapeHtml(it.display_title || it.title || it.name)}</div>
                <div class="rss-sub" title="${escapeHtml(it.group_key || '')}">${escapeHtml(it.group_key || '未分组')}</div>
            </td>
            <td>${formatMediaClassBadge(it.media_class)}</td>
            <td>${formatPoolStageBadge(it)}</td>
            <td>
                <div class="rss-nowrap" style="font-size:0.8125rem;font-weight:500">${it.progress}% · ${it.size_gb}G</div>
                <div class="rss-mini-bar"><div class="rss-mini-fill" style="width:${Math.min(100, it.progress)}%;background:${barColor}"></div></div>
                <div class="rss-nowrap" style="font-size:0.72rem;color:var(--text-muted)">${escapeHtml(formatQbStateCn(it.state))}</div>
            </td>
            <td>
                <div class="rss-nowrap" style="font-size:0.8125rem;color:${dlColor};font-weight:500">↓ ${it.dlspeed_mb} MB/s</div>
                <div class="rss-nowrap" style="font-size:0.72rem;color:var(--text-muted)">↑ ${it.upspeed_mb} MB/s · 种 ${it.num_seeds}</div>
            </td>
            <td>
                <div class="rss-nowrap" style="font-size:0.8125rem">${it.quality_score || '-'} 分</div>
                <div class="rss-nowrap" style="font-size:0.72rem;color:var(--text-muted)">分享率 ${it.ratio}</div>
            </td>
            <td>
                <div class="rss-actions">
                    ${canSetWinner ? `<button class="btn btn-secondary btn-sm" data-rss-action="set_winner" data-hash="${escapeHtml(it.hash)}">设为主版</button>` : ''}
                    ${canWake ? `<button class="btn btn-primary btn-sm" data-rss-action="wake" data-hash="${escapeHtml(it.hash)}">立即上传</button>` : ''}
                    <button class="btn btn-danger btn-sm" data-rss-action="eliminate" data-hash="${escapeHtml(it.hash)}">删除</button>
                </div>
            </td>
        </tr>`;
    }).join('');
}

async function loadRssPool() {
    if (!el.rssPoolTableBody) return;
    try {
        const res = await loadRssPickerPoolFromApi();
        state.rssPoolItems = res.items || [];
        renderRssPoolTable();
    } catch (e) {
        el.rssPoolTableBody.innerHTML = `<tr><td colspan="7" style="color:var(--red)">加载失败: ${escapeHtml(e.message)}</td></tr>`;
    }
}

async function loadRssCandidates() {
    if (!el.rssCandTableBody) return;
    try {
        const res = await loadRssPickerCandidatesFromApi(state.rssCandVerdict, state.rssCandSearch, state.rssCandPage, state.rssCandPageSize);
        const items = res.items || [];
        const total = res.total || 0;
        const maxPage = Math.max(1, Math.ceil(total / state.rssCandPageSize));
        if (el.rssCandPageInfo) el.rssCandPageInfo.textContent = `第 ${state.rssCandPage} / ${maxPage} 页（共 ${total} 条）`;
        if (el.rssCandPrevBtn) el.rssCandPrevBtn.disabled = state.rssCandPage <= 1;
        if (el.rssCandNextBtn) el.rssCandNextBtn.disabled = state.rssCandPage >= maxPage;
        if (!items.length) {
            el.rssCandTableBody.innerHTML = '<tr><td colspan="6"><div class="empty-state"><p>暂无匹配记录</p></div></td></tr>';
            return;
        }
        const verdictBadgeMap = {
            'comparing': ['badge-warning', '对比中'],
            'rapid_wait': ['badge-info', '等秒传'],
            'ready': ['badge-success', '待上传'],
            'done': ['badge-success', '已完结'],
            'eliminated': ['badge-danger', '已淘汰'],
            'stalled': ['badge-danger', '死种清理'],
            'skip': ['', '跳过'],
            'pending': ['', '待处理'],
        };
        el.rssCandTableBody.innerHTML = items.map(r => {
            const vb = verdictBadgeMap[r.verdict] || ['', r.verdict];
            const gb = ((r.size_bytes || 0) / (1024 ** 3)).toFixed(2);
            return `<tr>
                <td>${r.torrent_id}</td>
                <td>
                    <div class="rss-title" title="${escapeHtml(r.display_title || r.title)}">${escapeHtml(r.display_title || r.title)}</div>
                    <div class="rss-sub" title="${escapeHtml(r.group_key || '')}">${escapeHtml(r.group_key || '')}</div>
                </td>
                <td>
                    ${formatMediaClassBadge(r.media_class)}
                    <div style="font-size:0.75rem;color:var(--text-muted);margin-top:3px">${gb} GB · 剩免 ${r.free_left_hours ?? '-'}h</div>
                </td>
                <td>做种 ${r.seeders ?? 0} · 评分 ${r.quality_score ?? 0}</td>
                <td>
                    <span class="badge ${vb[0]}">${escapeHtml(vb[1])}</span>
                    <div style="font-size:0.75rem;color:var(--text-muted);margin-top:2px">${escapeHtml(r.reason || '')}</div>
                </td>
                <td style="font-size:0.8125rem;color:var(--text-muted)">${escapeHtml((r.pub_time || '').replace('T', ' ').slice(0, 19))}</td>
            </tr>`;
        }).join('');
    } catch (e) {
        el.rssCandTableBody.innerHTML = `<tr><td colspan="6" style="color:var(--red)">加载失败: ${escapeHtml(e.message)}</td></tr>`;
    }
}

async function runRssPickerNow() {
    if (el.rssRunNowBtn) el.rssRunNowBtn.disabled = true;
    try {
        showToast('正在执行一轮 RSS 抓种与对比池调度...', 'info');
        const res = await runRssPickerNowViaApi();
        if (res.skipped) {
            showToast(res.message || '正在执行中', 'warning');
        } else if (res.success) {
            const s = res.summary || {};
            showToast(`本轮完成：抓种 ${s.polled ?? 0} / 入池 ${s.admitted ?? 0} / 冠军 ${s.winners ?? 0} / 淘汰 ${s.eliminated ?? 0} / 唤醒 ${s.woken ?? 0}`, 'success');
        } else {
            showToast('执行失败: ' + (res.message || ''), 'error');
        }
        await loadRssPickerAll();
    } catch (e) {
        showToast('执行异常: ' + e.message, 'error');
    } finally {
        if (el.rssRunNowBtn) el.rssRunNowBtn.disabled = false;
    }
}

function handleRssPoolAction(qbHash, action) {
    const item = (state.rssPoolItems || []).find(x => (x.hash || '').toLowerCase() === (qbHash || '').toLowerCase());
    const isManual = Boolean(item && item.is_manual);
    const isIncompleteManual = Boolean(isManual && (item.progress || 0) < 100);
    const titleMap = {
        'wake': isManual ? '确认立即上传手动任务' : '确认立即唤醒上传',
        'eliminate': '确认淘汰删除种子',
        'set_winner': '确认设为该剧唯一版本',
    };
    const msgMap = {
        'wake': isIncompleteManual
            ? '该 8086 手动任务仍在下载中，确认后将标记为下载完成立即直传并绕过查重（国产剧会自动洗码）。'
            : (isManual
                ? '将立即重新触发该 8086 手动任务的整理与上传流程并绕过查重（国产剧会自动洗码）。'
                : '将取消秒传等待并立即交由整理上传流程（国产剧会自动洗码，外剧/动漫原文件直接测秒传）。'),
        'eliminate': '将从 qBittorrent 彻底删除该种子及本地文件（不上传网盘）。',
        'set_winner': '将立即锁定当前版本为冠军并删除同组其他对比版本，按类型路由上传或继续等秒传。',
    };
    showConfirm(titleMap[action] || '确认操作', msgMap[action] || '是否继续？', async () => {
        try {
            const res = await rssPickerActionViaApi(qbHash, action);
            showToast(res.message || '操作成功', 'success');
            await loadRssPickerAll();
        } catch (e) {
            showToast('操作失败: ' + e.message, 'error');
        }
    });
}

function showRssConfigModal() {
    const s = state.rssStatus || {};
    const elTitle = document.getElementById('modalTitle');
    const elBody = document.getElementById('modalBody');
    const elFooter = document.getElementById('modalFooter');
    const elConfirm = document.getElementById('modalConfirmBtn');
    const elCancel = document.getElementById('modalCancelBtn');

    if (elTitle) elTitle.textContent = 'RSS 订阅池策略与 Cookie 配置';
    if (elBody) {
        elBody.innerHTML = `
            <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px">
                <div>
                    <label class="form-label">启用自动轮询调度</label>
                    <select id="rc_enabled" class="form-input">
                        <option value="true" ${s.enabled ? 'selected' : ''}>启用</option>
                        <option value="false" ${!s.enabled ? 'selected' : ''}>停用</option>
                    </select>
                </div>
                <div>
                    <label class="form-label">轮询间隔（分钟）</label>
                    <input id="rc_poll" type="number" class="form-input" value="${s.poll_interval_min ?? 10}">
                </div>
                <div>
                    <label class="form-label">入池前元信息预对比（小时，0=立即下）</label>
                    <input id="rc_precompare" type="number" step="0.1" min="0" class="form-input" value="${s.pre_compare_wait_hours ?? 0.5}">
                </div>
                <div>
                    <label class="form-label">同剧多版本对比窗（小时）</label>
                    <input id="rc_compare" type="number" step="0.5" class="form-input" value="${s.compare_window_hours ?? 6}">
                </div>
                <div>
                    <label class="form-label">外剧/动漫保底直传时间（小时）</label>
                    <input id="rc_fdelay" type="number" step="1" class="form-input" value="${s.foreign_delay_hours ?? 48}">
                </div>
                <div>
                    <label class="form-label">试秒传探测间隔（小时，0=不提前试）</label>
                    <input id="rc_probe_h" type="number" step="0.05" min="0" class="form-input" value="${s.rapid_probe_interval_hours ?? 3}">
                </div>
                <div>
                    <label class="form-label">高水位连续未秒传转直传次数（0=死等保底）</label>
                    <input id="rc_maxprobes" type="number" min="0" class="form-input" value="${s.rapid_pressure_max_probes ?? 4}">
                </div>
                <div>
                    <label class="form-label">缓冲池预排空高水位（%，50-95）</label>
                    <input id="rc_hwmpct" type="number" step="1" min="50" max="95" class="form-input" value="${s.pool_high_watermark_pct ?? 85}">
                </div>
                <div>
                    <label class="form-label">等秒传最少保护时长（小时，防被提前踢出）</label>
                    <input id="rc_minrw" type="number" step="0.5" min="0" class="form-input" value="${s.min_rapid_wait_hours ?? 3}">
                </div>
                <div>
                    <label class="form-label">下载/对比区最大占比（%，30-95，留余量给等秒传）</label>
                    <input id="rc_cmppct" type="number" step="5" min="30" max="95" class="form-input" value="${s.comparing_pool_max_pct ?? 60}">
                </div>
                <div>
                    <label class="form-label">上传后最低保种时长（小时，0=立即删）</label>
                    <input id="rc_minseedh" type="number" step="1" min="0" class="form-input" value="${s.min_seed_hours ?? 0}">
                </div>
                <div>
                    <label class="form-label">热门外剧加速完成阈值 / 保底(h)</label>
                    <div style="display:flex;gap:6px">
                        <input id="rc_hotsnatched" type="number" min="1" class="form-input" value="${s.foreign_hot_min_snatched ?? 5}" title="完成数阈值">
                        <input id="rc_hotdelay" type="number" step="1" min="0" class="form-input" value="${s.foreign_hot_delay_hours ?? 12}" title="热门保底小时">
                    </div>
                </div>
                <div>
                    <label class="form-label">未入池候选过期清理（小时，0=不清理）</label>
                    <input id="rc_exp_h" type="number" step="6" min="0" class="form-input" value="${s.pending_expire_hours ?? 48}">
                </div>
                <div>
                    <label class="form-label">国产剧洗码前延迟（小时，0=立即）</label>
                    <input id="rc_ddelay" type="number" step="0.5" class="form-input" value="${s.domestic_delay_hours ?? 0}">
                </div>
                <div>
                    <label class="form-label">国产剧分辨率偏好</label>
                    <select id="rc_dpref" class="form-input">
                        <option value="best" ${(s.domestic_prefer || 'best') === 'best' ? 'selected' : ''}>最高画质优先 (2160p > 1080p)</option>
                        <option value="1080p" ${s.domestic_prefer === '1080p' ? 'selected' : ''}>1080p 优先</option>
                    </select>
                </div>
                <div>
                    <label class="form-label">缓冲池容量上限（GB）</label>
                    <input id="rc_cap" type="number" class="form-input" value="${s.pool_cap_gb ?? 100}">
                </div>
                <div>
                    <label class="form-label">单种体积上限-电影（GB）</label>
                    <input id="rc_maxsize" type="number" class="form-input" value="${s.max_torrent_size_gb ?? 15}">
                </div>
                <div>
                    <label class="form-label">单种上限-电影 WEB-DL（GB）</label>
                    <input id="rc_maxmweb" type="number" class="form-input" value="${s.max_movie_webdl_gb ?? 20}">
                </div>
                <div>
                    <label class="form-label">单种上限-剧集/动漫/合集（GB）</label>
                    <input id="rc_maxtvsize" type="number" class="form-input" value="${s.max_tv_size_gb ?? 35}">
                </div>
                <div>
                    <label class="form-label">大包仅下缺集上限（GB，0=不拆）</label>
                    <input id="rc_maxpart" type="number" class="form-input" value="${s.max_partial_pack_gb ?? 150}">
                </div>
                <div>
                    <label class="form-label">屏蔽组独播缺库兜底延迟（小时）</label>
                    <input id="rc_soloh" type="number" step="1" class="form-input" value="${s.solo_excluded_delay_hours ?? 12}">
                </div>
                <div>
                    <label class="form-label">前置屏蔽 REMUX / DIY / CAM 源</label>
                    <select id="rc_badfmt" class="form-input">
                        <option value="true" ${s.exclude_bad_formats !== false ? 'selected' : ''}>启用（屏蔽低质与原盘包）</option>
                        <option value="false" ${s.exclude_bad_formats === false ? 'selected' : ''}>停用</option>
                    </select>
                </div>
                <div>
                    <label class="form-label">最小做种数门槛</label>
                    <input id="rc_minseed" type="number" class="form-input" value="${s.min_seeders ?? 1}">
                </div>
                <div>
                    <label class="form-label">龟速超时删除（活跃小时）</label>
                    <input id="rc_stallh" type="number" step="0.5" class="form-input" value="${s.stall_abort_hours ?? 1.5}">
                </div>
                <div>
                    <label class="form-label">最低速度要求（KB/s，低于则超时删）</label>
                    <input id="rc_minspd" type="number" step="10" class="form-input" value="${s.min_dl_speed_kbps ?? 100}">
                </div>
                <div>
                    <label class="form-label">每日下载上限（GB）</label>
                    <input id="rc_budget" type="number" class="form-input" value="${s.daily_download_budget_gb ?? 700}">
                </div>
                <div>
                    <label class="form-label">入池最低剩余免费时长（小时，防到期扣流量）</label>
                    <input id="rc_minfree" type="number" step="0.25" min="0" class="form-input" value="${s.min_free_left_hours ?? 0.5}">
                </div>
                <div>
                    <label class="form-label">Emya 库画质对比（优版则不传）</label>
                    <select id="rc_emyadedup" class="form-input">
                        <option value="true" ${s.emya_dedup_enabled !== false ? 'selected' : ''}>启用（优先查 Emya 数据库）</option>
                        <option value="false" ${s.emya_dedup_enabled === false ? 'selected' : ''}>停用</option>
                    </select>
                </div>
                <div>
                    <label class="form-label">Emya Emby API 地址（可选备用）</label>
                    <input id="rc_emyaurl" type="text" class="form-input" placeholder="https://your-emya-domain" value="${escapeHtml(s.emya_api_url || '')}">
                </div>
                <div style="grid-column:1/-1">
                    <label class="form-label">Emya API 密钥（可选，${s.has_emya_api_key ? '已配置，留空保持不变' : '未配置时自动直连 emya_db'}）</label>
                    <input id="rc_emyakey" type="password" class="form-input" placeholder="输入从 Emya 后台生成的原生 API 密钥...">
                </div>
            </div>
            <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-top:12px">
                <div>
                    <label class="form-label">PT 站点地址 site_base_url（NexusPHP 风格）</label>
                    <input id="rc_siteurl" type="text" class="form-input" placeholder="https://pt.example.com" value="${escapeHtml(s.site_base_url || '')}">
                </div>
                <div>
                    <label class="form-label">站点 Passkey（${s.has_passkey ? '已配置，留空保持不变' : '未配置'}）</label>
                    <input id="rc_passkey" type="password" class="form-input" placeholder="下载种子用的 passkey">
                </div>
            </div>
            <div style="margin-top:12px">
                <label class="form-label">更新站点 Cookie（留空则保持现有 Cookie 不变）</label>
                <textarea id="rc_cookie" class="form-input" rows="2" placeholder="c_secure_uid=...; c_secure_pass=..."></textarea>
            </div>
        `;
    }
    if (elFooter) elFooter.style.display = 'flex';
    if (elConfirm) {
        elConfirm.textContent = '保存并生效';
        elConfirm.onclick = async () => {
            const payload = {
                enabled: document.getElementById('rc_enabled').value === 'true',
                poll_interval_min: parseInt(document.getElementById('rc_poll').value || '10', 10),
                pre_compare_wait_hours: parseFloat(document.getElementById('rc_precompare').value || '0.5'),
                compare_window_hours: parseFloat(document.getElementById('rc_compare').value || '6'),
                min_seed_hours: parseFloat(document.getElementById('rc_minseedh').value || '0'),
                foreign_hot_min_snatched: parseInt(document.getElementById('rc_hotsnatched').value || '5', 10),
                foreign_hot_delay_hours: parseFloat(document.getElementById('rc_hotdelay').value || '12'),
                pending_expire_hours: parseFloat(document.getElementById('rc_exp_h').value || '48'),
                foreign_delay_hours: parseFloat(document.getElementById('rc_fdelay').value || '48'),
                rapid_probe_interval_hours: parseFloat(document.getElementById('rc_probe_h').value || '3'),
                rapid_pressure_max_probes: parseInt(document.getElementById('rc_maxprobes').value || '4', 10),
                pool_high_watermark_pct: parseFloat(document.getElementById('rc_hwmpct').value || '85'),
                min_rapid_wait_hours: parseFloat(document.getElementById('rc_minrw').value || '3'),
                comparing_pool_max_pct: parseFloat(document.getElementById('rc_cmppct').value || '60'),
                domestic_delay_hours: parseFloat(document.getElementById('rc_ddelay').value || '0'),
                domestic_prefer: document.getElementById('rc_dpref').value,
                pool_cap_gb: parseFloat(document.getElementById('rc_cap').value || '100'),
                max_torrent_size_gb: parseFloat(document.getElementById('rc_maxsize').value || '15'),
                max_tv_size_gb: parseFloat(document.getElementById('rc_maxtvsize').value || '35'),
                max_partial_pack_gb: parseFloat(document.getElementById('rc_maxpart').value || '150'),
                solo_excluded_delay_hours: parseFloat(document.getElementById('rc_soloh').value || '12'),
                max_movie_webdl_gb: parseFloat(document.getElementById('rc_maxmweb').value || '20'),
                exclude_bad_formats: document.getElementById('rc_badfmt').value === 'true',
                min_seeders: parseInt(document.getElementById('rc_minseed').value || '1', 10),
                stall_abort_hours: parseFloat(document.getElementById('rc_stallh').value || '1.5'),
                min_dl_speed_kbps: parseFloat(document.getElementById('rc_minspd').value || '100'),
                daily_download_budget_gb: parseFloat(document.getElementById('rc_budget').value || '700'),
                min_free_left_hours: parseFloat(document.getElementById('rc_minfree').value || '0.5'),
                emya_dedup_enabled: document.getElementById('rc_emyadedup').value === 'true',
                emya_api_url: (document.getElementById('rc_emyaurl').value || '').trim(),
                site_base_url: (document.getElementById('rc_siteurl').value || '').trim(),
            };
            const pk = (document.getElementById('rc_passkey').value || '').trim();
            if (pk) payload.passkey = pk;
            const ck = (document.getElementById('rc_cookie').value || '').trim();
            if (ck) payload.cookie = ck;
            const ekey = (document.getElementById('rc_emyakey').value || '').trim();
            if (ekey) payload.emya_api_key = ekey;
            hideModal();
            try {
                const res = await saveRssPickerConfigViaApi(payload);
                showToast(res.message || '配置已保存', 'success');
                await loadRssPickerAll();
            } catch (e) {
                showToast('保存失败: ' + e.message, 'error');
            }
        };
    }
    if (elCancel) elCancel.onclick = hideModal;
    showModal();
}

// ===== 影视订阅管理（MoviePilot 风格） =====

function switchSubFilter(st) {
    state.subFilterState = st;
    if (el.subFilterTabs) {
        el.subFilterTabs.forEach(t => t.classList.toggle('active', (t.dataset.state || '') === st));
    }
    renderSubscriptionsGrid();
}

function formatSubStateBadge(st) {
    if (st === 'R') return '<span class="badge badge-success">订阅中</span>';
    if (st === 'S') return '<span class="badge badge-warning">已暂停</span>';
    if (st === 'C') return '<span class="badge badge-info">已完成</span>';
    return `<span class="badge">${escapeHtml(st || '未知')}</span>`;
}

function formatWashModeBadge(sub) {
    if (sub.wash_mode === 'force') return '<span class="badge badge-info">强制洗码</span>';
    if (sub.wash_mode === 'none') return '<span class="badge">不洗码</span>';
    return sub.is_domestic
        ? '<span class="badge badge-info">国产 · 自动洗码</span>'
        : '<span class="badge">自动洗码策略</span>';
}

async function loadSubscriptions() {
    if (!el.subGridContainer) return;
    try {
        const res = await listSubscriptionsApi();
        state.subItems = res.items || [];
        const items = state.subItems;
        if (el.subStatTotal) el.subStatTotal.textContent = String(items.length);
        if (el.subStatRunning) el.subStatRunning.textContent = String(items.filter(x => x.state === 'R').length);
        if (el.subStatCompleted) el.subStatCompleted.textContent = String(items.filter(x => x.state === 'C').length);
        if (el.subStatHits) {
            const totalHits = items.reduce((acc, x) => acc + (x.hit_count || 0), 0);
            el.subStatHits.textContent = String(totalHits);
        }
        renderSubscriptionsGrid();
    } catch (e) {
        el.subGridContainer.innerHTML = `<div class="empty-state" style="color:var(--red)"><p>加载订阅失败: ${escapeHtml(e.message)}</p></div>`;
    }
}

function renderSubscriptionsGrid() {
    if (!el.subGridContainer) return;
    let items = state.subItems || [];
    if (state.subFilterState) {
        items = items.filter(x => x.state === state.subFilterState);
    }
    if (state.subSearch) {
        const q = state.subSearch.toLowerCase();
        items = items.filter(x => (
            (x.title || '') + ' ' + (x.original_title || '') + ' ' +
            (x.english_title || '') + ' ' + (x.keywords || '') + ' ' + (x.tmdb_id || '')
        ).toLowerCase().includes(q));
    }
    if (!items.length) {
        el.subGridContainer.innerHTML = '<div class="empty-state" style="grid-column:1/-1"><p>暂无订阅，点击右上角「+ 添加订阅」手动选择剧集或电影</p></div>';
        return;
    }
    el.subGridContainer.innerHTML = items.map(sub => {
        const posterHtml = sub.poster_url
            ? `<img class="sub-poster" src="${escapeHtml(sub.poster_url)}" alt="${escapeHtml(sub.title)}" loading="lazy" onerror="this.style.display='none'">`
            : `<div class="sub-poster">${escapeHtml(sub.media_type === 'movie' ? '电影' : '剧集')}</div>`;
        const seasonTag = sub.media_type === 'tv' ? `S${String(sub.season || 1).padStart(2, '0')}` : '电影';
        const eps = sub.downloaded_episodes || [];
        let pct = 0;
        if (sub.media_type === 'movie') {
            pct = eps.includes(1) ? 100 : 0;
        } else if (sub.total_episode > 0) {
            const expected = Math.max(1, sub.total_episode - (sub.start_episode || 1) + 1);
            const done = eps.filter(e => e >= (sub.start_episode || 1) && e <= sub.total_episode).length;
            pct = Math.min(100, Math.round((done / expected) * 100));
        } else {
            pct = eps.length > 0 ? 50 : 0;
        }
        const epsPreview = eps.length
            ? (sub.media_type === 'movie' ? '已命中片源' : `已追集: ${eps.slice(0, 12).join(',')}${eps.length > 12 ? '...' : ''}`)
            : '尚未命中';
        const timeHint = sub.last_match_at
            ? `最近命中 ${sub.last_match_at.replace('T', ' ').slice(5, 16)}`
            : (sub.last_search_at ? `最近搜种 ${sub.last_search_at.replace('T', ' ').slice(5, 16)}` : '待搜种');

        return `<div class="sub-card" data-sub-id="${sub.id}">
            <div class="sub-card-main">
                ${posterHtml}
                <div class="sub-info">
                    <div class="sub-title-row">
                        <div class="sub-title" title="${escapeHtml(sub.title)}">${escapeHtml(sub.title)} ${sub.year ? `<span style="color:var(--text-muted);font-weight:400">(${escapeHtml(sub.year)})</span>` : ''}</div>
                        ${formatSubStateBadge(sub.state)}
                    </div>
                    <div class="sub-meta" title="${escapeHtml(sub.english_title || sub.original_title || '')}">
                        ${escapeHtml(seasonTag)} · ${sub.tmdb_id ? `TMDB:${escapeHtml(sub.tmdb_id)}` : '自定义关键词'}${sub.english_title ? ` · ${escapeHtml(sub.english_title)}` : ''}
                    </div>
                    <div class="sub-badges">
                        ${formatWashModeBadge(sub)}
                        ${sub.immediate_upload ? '<span class="badge badge-success">命中直传</span>' : '<span class="badge badge-warning">进对比池</span>'}
                        ${sub.free_only ? '<span class="badge">仅免费</span>' : '<span class="badge badge-accent">不限免费</span>'}
                        ${sub.hit_count > 0 ? `<span class="badge">命中 ${sub.hit_count}</span>` : ''}
                    </div>
                    <div class="sub-progress-wrap">
                        <div class="sub-progress-text">
                            <span>${escapeHtml(sub.progress_text)}</span>
                            <span title="${escapeHtml(epsPreview)}">${escapeHtml(epsPreview)}</span>
                        </div>
                        <div class="sub-progress-bar"><div class="sub-progress-fill" style="width:${pct}%"></div></div>
                    </div>
                </div>
            </div>
            ${sub.last_error ? `<div style="padding:4px 14px 8px;font-size:0.75rem;color:var(--red)">异常: ${escapeHtml(sub.last_error)}</div>` : ''}
            <div class="sub-card-footer">
                <span style="font-size:0.73rem;color:var(--text-muted)">${escapeHtml(timeHint)}</span>
                <div class="sub-card-actions">
                    <button class="btn btn-primary btn-sm" data-sub-action="search" data-id="${sub.id}">立即搜种</button>
                    <button class="btn btn-secondary btn-sm" data-sub-action="hits" data-id="${sub.id}">命中(${sub.hit_count || 0})</button>
                    <button class="btn btn-secondary btn-sm" data-sub-action="edit" data-id="${sub.id}">编辑</button>
                    <button class="btn btn-secondary btn-sm" data-sub-action="toggle" data-id="${sub.id}">${sub.state === 'R' ? '暂停' : '恢复'}</button>
                    <button class="btn btn-danger btn-sm" data-sub-action="delete" data-id="${sub.id}">删除</button>
                </div>
            </div>
        </div>`;
    }).join('');
}

async function searchAllSubscriptionsNow() {
    if (el.subSearchAllBtn) el.subSearchAllBtn.disabled = true;
    try {
        showToast('正在为所有订阅搜种匹配...', 'info');
        const res = await searchAllSubscriptionsApi();
        const r = res.result || {};
        showToast(`搜种完成：站内搜索 ${r.searched ?? 0} 次 · 命中 ${r.matched ?? 0} · 下发 ${r.admitted ?? 0}`, 'success');
        await loadSubscriptions();
    } catch (e) {
        showToast('搜种失败: ' + e.message, 'error');
    } finally {
        if (el.subSearchAllBtn) el.subSearchAllBtn.disabled = false;
    }
}

async function searchOneSubscriptionNow(subId) {
    try {
        showToast('正在站点检索该订阅资源...', 'info');
        const res = await searchOneSubscriptionApi(subId);
        const r = res.result || {};
        showToast(`检索完成：命中 ${r.matched ?? 0} · 已下发 ${r.admitted ?? 0}`, (r.admitted || 0) > 0 ? 'success' : 'info');
        await loadSubscriptions();
    } catch (e) {
        showToast('检索失败: ' + e.message, 'error');
    }
}

async function toggleSubscriptionState(subId) {
    const sub = (state.subItems || []).find(x => x.id === Number(subId));
    if (!sub) return;
    const nextState = sub.state === 'R' ? 'S' : 'R';
    try {
        await updateSubscriptionApi(subId, { state: nextState });
        showToast(nextState === 'R' ? '已恢复订阅' : '已暂停订阅', 'success');
        await loadSubscriptions();
    } catch (e) {
        showToast('更新状态失败: ' + e.message, 'error');
    }
}

function confirmDeleteSubscription(subId) {
    const sub = (state.subItems || []).find(x => x.id === Number(subId));
    showConfirm('删除订阅', `确定删除订阅「${sub ? sub.title : subId}」及其命中记录吗？（不会删除已入库网盘文件）`, async () => {
        try {
            await deleteSubscriptionApi(subId);
            showToast('已删除订阅', 'success');
            await loadSubscriptions();
        } catch (e) {
            showToast('删除失败: ' + e.message, 'error');
        }
    });
}

async function showSubscriptionHitsModal(subId) {
    const sub = (state.subItems || []).find(x => x.id === Number(subId));
    const elTitle = document.getElementById('modalTitle');
    const elBody = document.getElementById('modalBody');
    const elFooter = document.getElementById('modalFooter');
    const elConfirm = document.getElementById('modalConfirmBtn');
    const elCancel = document.getElementById('modalCancelBtn');
    const modalBox = document.querySelector('#modalOverlay .modal');
    if (modalBox) modalBox.classList.add('modal-lg');

    if (elTitle) elTitle.textContent = `订阅命中记录 · ${sub ? sub.title : ''}`;
    if (elBody) elBody.innerHTML = '<div style="padding:20px;text-align:center;color:var(--text-muted)">加载中...</div>';
    if (elFooter) elFooter.style.display = 'flex';
    if (elConfirm) {
        elConfirm.textContent = '关闭';
        elConfirm.onclick = () => { if (modalBox) modalBox.classList.remove('modal-lg'); hideModal(); };
    }
    if (elCancel) elCancel.style.display = 'none';
    showModal();

    try {
        const res = await getSubscriptionHitsApi(subId);
        const hits = res.items || [];
        if (!hits.length) {
            elBody.innerHTML = '<div class="empty-state"><p>暂未命中任何种子，可点击卡片上的「立即搜种」检索站点</p></div>';
            return;
        }
        const statusMap = {
            'admitted': ['badge-info', '下载中'],
            'comparing': ['badge-warning', '对比观察中'],
            'ready': ['badge-success', '待上传入库'],
            'seeding': ['badge-success', '已上传保种'],
            'done': ['badge-success', '已完结'],
            'failed': ['badge-danger', '已淘汰/失败'],
        };
        elBody.innerHTML = `<div class="table-container"><table class="sub-hits-table">
            <colgroup><col class="col-id"><col class="col-name"><col class="col-ep"><col class="col-size"><col class="col-status"><col class="col-time"></colgroup>
            <thead><tr><th>ID</th><th>种子名称</th><th>集段</th><th>体积</th><th>状态</th><th>时间</th></tr></thead>
            <tbody>${hits.map(h => {
                const st = statusMap[h.status] || ['', h.status];
                const fullName = h.display_title || h.title || '';
                return `<tr>
                    <td>${h.torrent_id}</td>
                    <td class="sub-hit-name" title="${escapeHtml(fullName)}">${escapeHtml(fullName)}</td>
                    <td style="font-size:0.8125rem">${escapeHtml(h.episode_key || '-')}</td>
                    <td style="font-size:0.8125rem">${h.size_gb}G</td>
                    <td><span class="badge ${st[0]}">${escapeHtml(st[1])}</span></td>
                    <td style="font-size:0.75rem;color:var(--text-muted)">${escapeHtml((h.created_at || '').replace('T', ' ').slice(5, 16))}</td>
                </tr>`;
            }).join('')}</tbody>
        </table></div>`;
    } catch (e) {
        elBody.innerHTML = `<div style="color:var(--red)">加载失败: ${escapeHtml(e.message)}</div>`;
    }
}

function showAddSubscriptionModal() {
    const elTitle = document.getElementById('modalTitle');
    const elBody = document.getElementById('modalBody');
    const elFooter = document.getElementById('modalFooter');
    const elConfirm = document.getElementById('modalConfirmBtn');
    const elCancel = document.getElementById('modalCancelBtn');
    const modalBox = document.querySelector('#modalOverlay .modal');
    if (modalBox) modalBox.classList.add('modal-lg');

    let selectedItem = null;
    let selectedDetail = null;

    if (elTitle) elTitle.textContent = '添加影视订阅（TMDB 搜索 / 手动选择）';
    if (elCancel) { elCancel.style.display = ''; elCancel.onclick = () => { if (modalBox) modalBox.classList.remove('modal-lg'); hideModal(); }; }
    if (elFooter) elFooter.style.display = 'flex';

    if (elBody) {
        elBody.innerHTML = `
            <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
                <input id="subTmdbQuery" type="text" class="form-input" placeholder="输入中文名、英文名或 TMDB ID（如: 庆余年 / 81821）..." style="flex:1;min-width:220px">
                <button type="button" class="btn btn-primary btn-sm" id="subTmdbSearchBtn">搜索 TMDB</button>
                <button type="button" class="btn btn-secondary btn-sm" id="subSitePreviewBtn">站内搜种预览</button>
            </div>
            <div id="subTmdbResults" class="tmdb-search-list" style="display:none"></div>
            <div id="subSitePreviewBox" style="display:none;margin-top:10px;max-height:180px;overflow-y:auto;border:1px solid var(--border);border-radius:8px;padding:8px;background:var(--bg-tertiary)"></div>

            <div class="sub-form-grid">
                <div>
                    <label class="form-label">剧集 / 电影名称 *</label>
                    <input id="sub_title" type="text" class="form-input" placeholder="如：风生水起 / 庆余年">
                </div>
                <div>
                    <label class="form-label">类型</label>
                    <select id="sub_mtype" class="form-input">
                        <option value="tv">电视剧 / 动漫 / 综艺 / 纪录片</option>
                        <option value="movie">电影</option>
                    </select>
                </div>
                <div>
                    <label class="form-label">英文名 / 别名（匹配纯英文 PT 种子）</label>
                    <input id="sub_en_title" type="text" class="form-input" placeholder="自动填充或手动填写，如 Rising Turbulence">
                </div>
                <div>
                    <label class="form-label">年份</label>
                    <input id="sub_year" type="text" class="form-input" placeholder="如 2026">
                </div>
                <div id="subSeasonWrap">
                    <label class="form-label">订阅季号</label>
                    <select id="sub_season_sel" class="form-input" style="display:none"></select>
                    <input id="sub_season" type="number" min="1" class="form-input" value="1">
                </div>
                <div id="subTotalEpWrap">
                    <label class="form-label">总集数（0=持续追更）</label>
                    <input id="sub_total_ep" type="number" min="0" class="form-input" value="0">
                </div>
                <div>
                    <label class="form-label">起始集数</label>
                    <input id="sub_start_ep" type="number" min="1" class="form-input" value="1">
                </div>
                <div>
                    <label class="form-label">洗码策略（国产剧洗码直传）</label>
                    <select id="sub_wash_mode" class="form-input">
                        <option value="auto">自动（国产剧自动洗码）</option>
                        <option value="force">强制洗码（无论是否国产均洗码）</option>
                        <option value="none">不洗码（仅重命名上传）</option>
                    </select>
                </div>
                <div style="grid-column:1/-1">
                    <label class="form-label">额外匹配关键词（逗号分隔，用于别名/站点搜索）</label>
                    <input id="sub_keywords" type="text" class="form-input" placeholder="多个别名用逗号隔开">
                </div>
                <div>
                    <label class="form-label">包含正则（可选，如 2160p|4K）</label>
                    <input id="sub_include" type="text" class="form-input" placeholder="留空表示不限制画质">
                </div>
                <div>
                    <label class="form-label">排除正则（可选，如 720p|DV）</label>
                    <input id="sub_exclude" type="text" class="form-input" placeholder="留空表示不排除">
                </div>
                <div style="grid-column:1/-1;display:flex;gap:16px;flex-wrap:wrap;padding-top:4px">
                    <label style="display:flex;align-items:center;gap:6px;font-size:0.8125rem;cursor:pointer">
                        <input id="sub_immediate" type="checkbox" checked> 命中即立即上传（跳过对比池等待）
                    </label>
                    <label style="display:flex;align-items:center;gap:6px;font-size:0.8125rem;cursor:pointer">
                        <input id="sub_free_only" type="checkbox"> 仅限免费种（不勾选=只要有就下）
                    </label>
                    <label style="display:flex;align-items:center;gap:6px;font-size:0.8125rem;cursor:pointer">
                        <input id="sub_skip_emya" type="checkbox"> Emya已有时跳过（不勾选=只要有就上传）
                    </label>
                    <label style="display:flex;align-items:center;gap:6px;font-size:0.8125rem;cursor:pointer">
                        <input id="sub_run_now" type="checkbox" checked> 添加后立即站内搜种
                    </label>
                </div>
            </div>
        `;
    }

    const qInput = document.getElementById('subTmdbQuery');
    const searchBtn = document.getElementById('subTmdbSearchBtn');
    const previewBtn = document.getElementById('subSitePreviewBtn');
    const resultsDiv = document.getElementById('subTmdbResults');
    const previewBox = document.getElementById('subSitePreviewBox');
    const mtypeSel = document.getElementById('sub_mtype');
    const seasonSel = document.getElementById('sub_season_sel');
    const seasonInput = document.getElementById('sub_season');
    const totalEpInput = document.getElementById('sub_total_ep');

    const toggleTvFields = () => {
        const isTv = mtypeSel.value === 'tv';
        document.getElementById('subSeasonWrap').style.display = isTv ? '' : 'none';
        document.getElementById('subTotalEpWrap').style.display = isTv ? '' : 'none';
    };
    mtypeSel.addEventListener('change', toggleTvFields);

    const doTmdbSearch = async () => {
        const q = (qInput.value || '').trim();
        if (!q) return;
        searchBtn.disabled = true;
        searchBtn.textContent = '搜索中...';
        try {
            const res = await searchTmdbForSubApi(q);
            const items = res.items || [];
            resultsDiv.style.display = 'grid';
            if (!items.length) {
                resultsDiv.innerHTML = '<div style="grid-column:1/-1;color:var(--text-muted);font-size:0.8125rem;padding:8px">TMDB 未找到结果，可直接填写下方名称手动订阅</div>';
                return;
            }
            resultsDiv.innerHTML = items.map((it, idx) => `
                <div class="tmdb-search-item" data-idx="${idx}">
                    ${it.poster_url ? `<img src="${escapeHtml(it.poster_url)}" alt="">` : `<div class="tmdb-no-poster">${it.media_type === 'movie' ? '电影' : '剧集'}</div>`}
                    <div style="min-width:0;flex:1">
                        <div style="font-size:0.8125rem;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">${escapeHtml(it.title)}</div>
                        <div style="font-size:0.72rem;color:var(--text-muted)">${it.media_type === 'movie' ? '电影' : '剧集'} · ${escapeHtml(it.year || '-')} · ★${it.vote_average || '-'}</div>
                        <div style="font-size:0.7rem;color:var(--text-muted);display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden">${escapeHtml(it.overview || it.original_title || '')}</div>
                    </div>
                </div>
            `).join('');
            resultsDiv.querySelectorAll('.tmdb-search-item').forEach(elItem => {
                elItem.addEventListener('click', async () => {
                    resultsDiv.querySelectorAll('.tmdb-search-item').forEach(x => x.classList.remove('selected'));
                    elItem.classList.add('selected');
                    const picked = items[Number(elItem.dataset.idx)];
                    selectedItem = picked;
                    document.getElementById('sub_title').value = picked.title || '';
                    document.getElementById('sub_mtype').value = picked.media_type || 'tv';
                    document.getElementById('sub_year').value = picked.year || '';
                    toggleTvFields();
                    try {
                        const dRes = await getTmdbDetailForSubApi(picked.media_type, picked.tmdb_id);
                        const det = dRes.detail || {};
                        selectedDetail = det;
                        if (det.english_title && det.english_title !== det.title) {
                            document.getElementById('sub_en_title').value = det.english_title;
                        }
                        if (det.media_type === 'tv' && Array.isArray(det.seasons) && det.seasons.length) {
                            seasonSel.innerHTML = det.seasons.map(s =>
                                `<option value="${s.season_number}" data-eps="${s.episode_count}">${escapeHtml(s.name)} (S${String(s.season_number).padStart(2,'0')} · ${s.episode_count}集)</option>`
                            ).join('');
                            seasonSel.style.display = '';
                            seasonInput.style.display = 'none';
                            const lastS = det.seasons[det.seasons.length - 1];
                            seasonSel.value = String(lastS.season_number);
                            seasonInput.value = String(lastS.season_number);
                            totalEpInput.value = String(lastS.episode_count || 0);
                            seasonSel.onchange = () => {
                                const opt = seasonSel.options[seasonSel.selectedIndex];
                                seasonInput.value = seasonSel.value;
                                totalEpInput.value = opt ? (opt.dataset.eps || '0') : '0';
                            };
                        } else {
                            seasonSel.style.display = 'none';
                            seasonInput.style.display = '';
                        }
                    } catch (_) {}
                });
            });
        } catch (e) {
            showToast('TMDB 搜索失败: ' + e.message, 'error');
        } finally {
            searchBtn.disabled = false;
            searchBtn.textContent = '搜索 TMDB';
        }
    };
    searchBtn.addEventListener('click', doTmdbSearch);
    qInput.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); doTmdbSearch(); } });

    previewBtn.addEventListener('click', async () => {
        const q = (document.getElementById('sub_title').value || qInput.value || document.getElementById('sub_en_title').value || '').trim();
        if (!q) { showToast('请先输入片名再预览站内资源', 'warning'); return; }
        previewBtn.disabled = true;
        previewBtn.textContent = '检索中...';
        try {
            const res = await searchSitePreviewForSubApi(q);
            const rows = res.items || [];
            previewBox.style.display = 'block';
            if (!rows.length) {
                previewBox.innerHTML = `<div style="font-size:0.8rem;color:var(--text-muted)">站点搜索「${escapeHtml(q)}」暂无结果（可尝试用英文名再搜一次）</div>`;
            } else {
                previewBox.innerHTML = `<div style="font-size:0.75rem;color:var(--text-muted);margin-bottom:6px">站点「${escapeHtml(q)}」搜到 ${rows.length} 条：</div>` +
                    rows.slice(0, 15).map(r => `<div style="font-size:0.76rem;padding:4px 0;border-bottom:1px solid var(--border);display:flex;justify-content:space-between;gap:8px">
                        <span style="word-break:break-word">${escapeHtml(r.display_title || r.title)}</span>
                        <span style="white-space:nowrap;color:var(--text-muted)">${r.size_gb}G · 种${r.seeders}${r.free ? ' · <span style="color:var(--green)">免费</span>' : ''}</span>
                    </div>`).join('');
            }
        } catch (e) {
            showToast('站内搜索失败: ' + e.message, 'error');
        } finally {
            previewBtn.disabled = false;
            previewBtn.textContent = '站内搜种预览';
        }
    });

    if (elConfirm) {
        elConfirm.textContent = '确认添加订阅';
        elConfirm.onclick = async () => {
            const title = (document.getElementById('sub_title').value || '').trim();
            if (!title) { showToast('请填写剧集或电影名称', 'warning'); return; }
            const srcMeta = selectedDetail || selectedItem || {};
            const payload = {
                tmdb_id: srcMeta.tmdb_id || '',
                media_type: document.getElementById('sub_mtype').value,
                title,
                original_title: srcMeta.original_title || '',
                english_title: (document.getElementById('sub_en_title').value || '').trim(),
                year: (document.getElementById('sub_year').value || '').trim(),
                season: parseInt(document.getElementById('sub_season').value || '1', 10),
                total_episode: parseInt(document.getElementById('sub_total_ep').value || '0', 10),
                start_episode: parseInt(document.getElementById('sub_start_ep').value || '1', 10),
                poster_path: srcMeta.poster_path || '',
                overview: srcMeta.overview || '',
                origin_country: srcMeta.origin_country || '',
                original_language: srcMeta.original_language || '',
                keywords: (document.getElementById('sub_keywords').value || '').trim(),
                include_regex: (document.getElementById('sub_include').value || '').trim(),
                exclude_regex: (document.getElementById('sub_exclude').value || '').trim(),
                wash_mode: document.getElementById('sub_wash_mode').value,
                immediate_upload: document.getElementById('sub_immediate').checked,
                free_only: document.getElementById('sub_free_only').checked,
                skip_emya_dup: document.getElementById('sub_skip_emya').checked,
                run_now: document.getElementById('sub_run_now').checked,
            };
            try {
                const res = await createSubscriptionApi(payload);
                if (modalBox) modalBox.classList.remove('modal-lg');
                hideModal();
                const sr = res.search_result;
                showToast(
                    sr ? `已添加订阅，站内匹配 ${sr.matched ?? 0} / 下发 ${sr.admitted ?? 0}` : '已添加订阅',
                    'success'
                );
                await loadSubscriptions();
            } catch (e) {
                showToast('添加失败: ' + e.message, 'error');
            }
        };
    }
    showModal();
}

function showEditSubscriptionModal(subId) {
    const sub = (state.subItems || []).find(x => x.id === Number(subId));
    if (!sub) return;
    const elTitle = document.getElementById('modalTitle');
    const elBody = document.getElementById('modalBody');
    const elFooter = document.getElementById('modalFooter');
    const elConfirm = document.getElementById('modalConfirmBtn');
    const elCancel = document.getElementById('modalCancelBtn');
    const modalBox = document.querySelector('#modalOverlay .modal');
    if (modalBox) modalBox.classList.add('modal-lg');

    if (elTitle) elTitle.textContent = `编辑订阅 · ${sub.title}`;
    if (elCancel) { elCancel.style.display = ''; elCancel.onclick = () => { if (modalBox) modalBox.classList.remove('modal-lg'); hideModal(); }; }
    if (elFooter) elFooter.style.display = 'flex';

    if (elBody) {
        elBody.innerHTML = `<div class="sub-form-grid">
            <div><label class="form-label">剧名 / 片名</label><input id="es_title" class="form-input" value="${escapeHtml(sub.title)}"></div>
            <div><label class="form-label">英文名 / 别名</label><input id="es_en" class="form-input" value="${escapeHtml(sub.english_title || '')}"></div>
            <div><label class="form-label">季号</label><input id="es_season" type="number" min="1" class="form-input" value="${sub.season || 1}"></div>
            <div><label class="form-label">总集数（0=持续追更）</label><input id="es_total" type="number" min="0" class="form-input" value="${sub.total_episode || 0}"></div>
            <div><label class="form-label">起始集数</label><input id="es_start" type="number" min="1" class="form-input" value="${sub.start_episode || 1}"></div>
            <div><label class="form-label">状态</label>
                <select id="es_state" class="form-input">
                    <option value="R" ${sub.state === 'R' ? 'selected' : ''}>订阅中 (R)</option>
                    <option value="S" ${sub.state === 'S' ? 'selected' : ''}>已暂停 (S)</option>
                    <option value="C" ${sub.state === 'C' ? 'selected' : ''}>已完成 (C)</option>
                </select>
            </div>
            <div><label class="form-label">洗码策略</label>
                <select id="es_wash" class="form-input">
                    <option value="auto" ${sub.wash_mode === 'auto' ? 'selected' : ''}>自动（国产剧自动洗码）</option>
                    <option value="force" ${sub.wash_mode === 'force' ? 'selected' : ''}>强制洗码</option>
                    <option value="none" ${sub.wash_mode === 'none' ? 'selected' : ''}>不洗码</option>
                </select>
            </div>
            <div><label class="form-label">额外关键词</label><input id="es_kw" class="form-input" value="${escapeHtml(sub.keywords || '')}"></div>
            <div><label class="form-label">包含正则</label><input id="es_inc" class="form-input" value="${escapeHtml(sub.include_regex || '')}"></div>
            <div><label class="form-label">排除正则</label><input id="es_exc" class="form-input" value="${escapeHtml(sub.exclude_regex || '')}"></div>
            <div style="grid-column:1/-1"><label class="form-label">已追集数（逗号分隔，清空可重追）</label><input id="es_eps" class="form-input" value="${escapeHtml((sub.downloaded_episodes || []).join(','))}"></div>
            <div style="grid-column:1/-1;display:flex;gap:16px;flex-wrap:wrap">
                <label style="display:flex;align-items:center;gap:6px;font-size:0.8125rem;cursor:pointer">
                    <input id="es_imm" type="checkbox" ${sub.immediate_upload ? 'checked' : ''}> 命中即立即上传
                </label>
                <label style="display:flex;align-items:center;gap:6px;font-size:0.8125rem;cursor:pointer">
                    <input id="es_free" type="checkbox" ${sub.free_only ? 'checked' : ''}> 仅限免费种
                </label>
                <label style="display:flex;align-items:center;gap:6px;font-size:0.8125rem;cursor:pointer">
                    <input id="es_skip_emya" type="checkbox" ${sub.skip_emya_dup ? 'checked' : ''}> Emya已有时跳过
                </label>
            </div>
        </div>`;
    }

    if (elConfirm) {
        elConfirm.textContent = '保存修改';
        elConfirm.onclick = async () => {
            const epsRaw = (document.getElementById('es_eps').value || '').trim();
            const epsArr = epsRaw
                ? epsRaw.split(/[,，\s]+/).map(x => parseInt(x, 10)).filter(n => !isNaN(n) && n > 0)
                : [];
            const payload = {
                title: (document.getElementById('es_title').value || '').trim(),
                english_title: (document.getElementById('es_en').value || '').trim(),
                season: parseInt(document.getElementById('es_season').value || '1', 10),
                total_episode: parseInt(document.getElementById('es_total').value || '0', 10),
                start_episode: parseInt(document.getElementById('es_start').value || '1', 10),
                state: document.getElementById('es_state').value,
                wash_mode: document.getElementById('es_wash').value,
                keywords: (document.getElementById('es_kw').value || '').trim(),
                include_regex: (document.getElementById('es_inc').value || '').trim(),
                exclude_regex: (document.getElementById('es_exc').value || '').trim(),
                downloaded_episodes: epsArr,
                immediate_upload: document.getElementById('es_imm').checked,
                free_only: document.getElementById('es_free').checked,
                skip_emya_dup: document.getElementById('es_skip_emya').checked,
            };
            try {
                await updateSubscriptionApi(subId, payload);
                if (modalBox) modalBox.classList.remove('modal-lg');
                hideModal();
                showToast('订阅配置已更新', 'success');
                await loadSubscriptions();
            } catch (e) {
                showToast('保存失败: ' + e.message, 'error');
            }
        };
    }
    showModal();
}

