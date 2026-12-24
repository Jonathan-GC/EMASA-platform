<template>
  <ion-page>
    <ion-content :fullscreen="true" class="custom">
      <div v-if="pageReady && dataReady" class="current-dashboard">
        <TabsDeviceMeasurements
          :key="deviceId"
          :device-id="deviceId"
          :is-connected="isConnected"
          :reconnect-attempts="reconnectAttempts"
          :device="device"
          :measurements="measurements"
          :measurement-streams="measurementStreams"
        />
      </div>

      <div v-else class="page-loading">
        <ion-spinner name="crescent"></ion-spinner>
        <p>Preparando página...</p>
      </div>
    </ion-content>
  </ion-page>
</template>

<script setup>
import { ref, onMounted, computed } from 'vue'
import { onIonViewWillEnter, onIonViewDidEnter } from '@ionic/vue'
import { useRoute } from 'vue-router'
import TabsDeviceMeasurements from '../../../../../components/tabs/tabsDeviceMeasurements.vue'
import { useWebSocket } from '@composables/useWebSocket.js'
import { useMeasurementDataProcessor } from '@composables/useMeasurementDataProcessor.js'
import { useBatteryDataProcessor } from '@composables/useBatteryDataProcessor.js'
import { MEASUREMENT_PROFILES, getProfileByValue } from '@/data/measurementProfiles.js'
import API from '@/utils/api/api.js'

const route = useRoute()
const deviceId = route.params.device_id

const { isConnected, reconnectAttempts, setOnMessage } = useWebSocket(deviceId)

// Mapa de procesadores por ref (tipo de medición).
// processorVersion fuerza re-evaluación del computed cuando se registra un tipo nuevo.
const measurementProcessors = new Map()
const processorVersion = ref(0)

const createProcessorForType = (type, config = {}) => {
  if (type === 'battery') {
    return useBatteryDataProcessor()
  }

  const profile = getProfileByValue(type)
  const fallbackLabel = type.charAt(0).toUpperCase() + type.slice(1)
  return useMeasurementDataProcessor({
    measurementType: type,
    chartLabel: config.label || profile?.label || fallbackLabel,
    unit: config.unit || profile?.unit || ''
  })
}

const registerMeasurementProcessor = (measurementType, config = {}) => {
  const type = measurementType?.toLowerCase()
  if (!type) return null

  if (measurementProcessors.has(type)) {
    return measurementProcessors.get(type)
  }

  const processor = createProcessorForType(type, config)
  measurementProcessors.set(type, processor)
  processorVersion.value++
  return processor
}

// Pre-registrar todos los perfiles conocidos para que el stream exista desde el inicio.
MEASUREMENT_PROFILES.forEach((profile) => {
  registerMeasurementProcessor(profile.value)
})

const handleWebSocketMessage = (data) => {
  measurementProcessors.forEach((processor) => {
    processor.processIncomingData(data)
  })
}

// Stream unificado por ref: lo consume tabsDeviceMeasurements.
const measurementStreams = computed(() => {
  // dependencia explícita para registrar tipos nuevos post-mount
  processorVersion.value
  const streams = {}
  measurementProcessors.forEach((processor, type) => {
    streams[type] = {
      chartDataFragments: processor.chartDataFragments.value,
      latestDataPoints: processor.latestDataPoints.value,
      recentMessages: processor.recentMessages.value,
      device: processor.lastDevice.value,
      chartKey: processor.chartKey.value
    }
  })
  return streams
})

// Dispositivo "principal" para cabeceras: el primero con datos, o null.
const device = computed(() => {
  for (const processor of measurementProcessors.values()) {
    if (processor.lastDevice.value) return processor.lastDevice.value
  }
  return null
})

const pageReady = ref(false)
const dataReady = ref(false)
const measurements = ref([])

const fetchAndRegisterMeasurements = async () => {
  try {
    const response = await API.get(API.DEVICE_GET_MEASUREMENTS(deviceId))
    measurements.value = Array.isArray(response) ? response : [response]

    measurements.value.forEach((m) => {
      const type = m.ref?.toLowerCase()
      // Asegura procesador para mediciones fuera del catálogo de perfiles.
      registerMeasurementProcessor(type, {
        unit: m.unit,
        label: m.label || m.ref
      })
    })
  } catch (error) {
    console.error('❌ Error fetching measurements:', error)
  }
}

const preloadLastMeasurements = async () => {
  try {
    const response = await API.get(`${API.DEVICE_LAST_MEASUREMENT(deviceId)}?limit=10`)
    if (response) {
      measurementProcessors.forEach((processor) => {
        processor.processIncomingData(response, true)
      })
    }
  } catch (error) {
    console.error('❌ Error preloading measurements:', error)
  }
}

onIonViewWillEnter(() => {
  pageReady.value = false
})

onIonViewDidEnter(() => {
  pageReady.value = true
})

onMounted(async () => {
  await fetchAndRegisterMeasurements()
  dataReady.value = true
  preloadLastMeasurements()
  setOnMessage(handleWebSocketMessage)
})
</script>

<style scoped>
@import '@assets/css/dashboard.css';

.current-dashboard {
  padding: 20px;
}

.page-loading {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  padding: 40px 0;
  gap: 12px;
}

@media (max-width: 768px) {
  .current-dashboard {
    padding: 15px;
  }
}
</style>
