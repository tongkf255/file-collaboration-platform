import { createRouter, createWebHashHistory } from 'vue-router';
import { AuthPageLayout } from '@vben/layouts';
import Login from './Login.vue';
import Shell from './Shell.vue';
import Overview from './Overview.vue';
import Account from './Account.vue';
import Users from './Users.vue';
import Teams from './Teams.vue';
import Team from './Team.vue';
import Space from './Space.vue';
import Audit from './Audit.vue';
import DeletedFiles from './DeletedFiles.vue';
export const router = createRouter({
  history: createWebHashHistory(),
  routes: [
    { path: '/auth', component: AuthPageLayout, props: { appName: '', logo: '', pageTitle: '让协作有序，让文件各有所属', pageDescription: '连接团队、文件与日常工作', toolbar: false, copyright: false }, children: [{ path: 'login', component: Login, meta: { title: '登录' } }] },
    { path: '/', component: Shell, meta: { title: '平台', hideInBreadcrumb: true }, redirect: '/overview', children: [
      { path: 'overview', name: 'Overview', component: Overview, meta: { title: '工作空间' } },
      { path: 'account', name: 'Account', component: Account, meta: { title: '我的账号' } },
      { path: 'users', name: 'Users', component: Users, meta: { title: '用户管理' } },
      { path: 'teams', name: 'Teams', component: Teams, meta: { title: '团队管理' } },
      { path: 'teams/:id', name: 'Team', component: Team, meta: { title: '团队成员' } },
      { path: 'spaces/:id', name: 'Space', component: Space, meta: { title: '空间详情' } },
      { path: 'deleted-files', name: 'DeletedFiles', component: DeletedFiles, meta: { title: '团队回收站' } },
      { path: 'audit', name: 'Audit', component: Audit, meta: { title: '操作审计' } },
    ] },
    { path: '/:pathMatch(.*)*', redirect: '/overview' },
  ],
});

