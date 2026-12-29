import { createApp } from 'vue'
import { createPinia } from 'pinia'
import { installElementPlus } from './elementPlus'
import 'element-plus/dist/index.css'

import App from './App.vue'
import router from './router'
import { bindAuthUnauthorizedHandler } from './stores/authStore'
import './styles/global.css'

const app = createApp(App)
const pinia = createPinia()

app.use(pinia)
bindAuthUnauthorizedHandler(router)
app.use(router)
installElementPlus(app)

app.mount('#app')
