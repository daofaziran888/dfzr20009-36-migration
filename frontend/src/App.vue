<template>
  <div class="app-shell">
    <aside class="app-side">
      <h1 class="app-title">非遗工坊传承平台</h1>
      <nav class="nav-list">
        <RouterLink v-for="item in navItems" :key="item.path" :to="item.path" class="nav-item">
          {{ item.label }}
        </RouterLink>
      </nav>
    </aside>
    <main class="app-main">
      <header class="app-head">
        <span class="head-desc">非遗传承人、大师和学员在工坊传承平台中管理谱系关系、技艺步骤与授徒考核，确保手工技艺按代际脉络完整传承。</span>
      </header>
      <RouterView :key="$route.path" />
    </main>
  </div>
</template>

<script setup lang="ts">
const navItems = [{ label: "运营概览", path: "/" }, { label: "工坊名录", path: "/workshop" }, { label: "谱系脉络", path: "/lineage" }, { label: "技艺步骤", path: "/technique" }, { label: "授徒记录", path: "/apprentice" }, { label: "作品收录", path: "/artifact" }, { label: "展览排期", path: "/exhibition" }, { label: "评级申报", path: "/review" }, { label: "传承经费", path: "/funding" }, { label: "培训课程", path: "/training" }, { label: "考核评估", path: "/assessment" }, { label: "结构化考评结果", path: "/assessment_result" }, { label: "媒体报道", path: "/media" }, { label: "档案归档", path: "/archive" }, { label: "交流访问", path: "/exchange" }, { label: "技艺对比", path: "/comparison" }, { label: "原料采购", path: "/material" }, { label: "工具养护", path: "/tool_maintenance" }, { label: "成果发布", path: "/publish" }, { label: "社区推广", path: "/community" }]
</script>
