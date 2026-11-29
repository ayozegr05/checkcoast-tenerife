import Constants from 'expo-constants';
import * as Device from 'expo-device';
import * as Notifications from 'expo-notifications';
import { Platform } from 'react-native';

import { colors } from './theme';

import { registerDevice, reportClientEvent } from './api';

// Con la app en primer plano: banner + bandeja + sonido
Notifications.setNotificationHandler({
  handleNotification: async () => ({
    shouldPlaySound: true,
    shouldSetBadge: false,
    shouldShowBanner: true,
    shouldShowList: true,
  }),
});

// Pide permiso, obtiene el Expo push token y lo registra en el backend.
// Devuelve true si los avisos quedan activos — los fallos se reportan
// al backend (/client-events) y la app los muestra en Ayuda con
// opción de reintentar.
export async function setupPushNotifications(): Promise<boolean> {
  if (Platform.OS === 'android') {
    // Tres canales por tipo de hecho — el usuario silencia el que no
    // quiera desde Ajustes del sistema, sin preferencias en la app:
    // cierres = cerrada/reabierta; registro = Sanidad (prohibiciones,
    // avisos, actas); noticias = contexto sin cambio de estado.
    // 'alerts' se mantiene por compatibilidad con mensajes antiguos.
    await Promise.all([
      Notifications.setNotificationChannelAsync('cierres', {
        name: 'Cierres y reaperturas',
        importance: Notifications.AndroidImportance.HIGH,
        vibrationPattern: [0, 250, 250, 250],
        lightColor: colors.primary,
      }),
      Notifications.setNotificationChannelAsync('registro', {
        name: 'Registro de Sanidad',
        importance: Notifications.AndroidImportance.HIGH,
        vibrationPattern: [0, 250, 250, 250],
        lightColor: colors.primary,
      }),
      Notifications.setNotificationChannelAsync('noticias', {
        name: 'Noticias de playas',
        importance: Notifications.AndroidImportance.DEFAULT,
        vibrationPattern: [0, 250, 250, 250],
        lightColor: colors.primary,
      }),
      Notifications.setNotificationChannelAsync('alerts', {
        name: 'Alertas de playas',
        importance: Notifications.AndroidImportance.HIGH,
        vibrationPattern: [0, 250, 250, 250],
        lightColor: colors.primary,
      }),
    ]);
  }
  if (!Device.isDevice) return true; // sin push en emulador/Expo Go

  const { status: existing } = await Notifications.getPermissionsAsync();
  let status = existing;
  if (existing !== 'granted') {
    ({ status } = await Notifications.requestPermissionsAsync());
  }
  if (status !== 'granted') return false;

  const projectId = Constants.expoConfig?.extra?.eas?.projectId as
    string | undefined;
  if (!projectId) {
    console.warn('Push: projectId no encontrado en expoConfig');
    reportClientEvent(
      'push_register_failed',
      Platform.OS,
      'projectId ausente en expoConfig',
    );
    return false;
  }

  try {
    const token = (await Notifications.getExpoPushTokenAsync({ projectId }))
      .data;
    await registerDevice(token, Platform.OS);
    return true;
  } catch (e) {
    console.warn('Push: registro fallido', e);
    reportClientEvent(
      'push_register_failed',
      Platform.OS,
      e instanceof Error ? e.message : String(e),
    );
    return false;
  }
}
